from __future__ import annotations

from dataclasses import dataclass
from inspect import Parameter, signature
from re import fullmatch as re_fullmatch
from typing import TYPE_CHECKING, Any, Callable, Literal, overload

from pydantic import BaseModel

from iceaxe_sqlite.logging import LOGGER
from iceaxe_sqlite.queries_str import QueryIdentifier
from iceaxe_sqlite.session import DBConnection
from iceaxe_sqlite.sql_types import ColumnType, ConstraintType
from iceaxe_sqlite.sqlite import ForeignKeyModifications

if TYPE_CHECKING:
    from iceaxe_sqlite.schemas.db_stubs import DBConstraint


class ForeignKeyConstraint(BaseModel):
    target_table: str
    target_columns: frozenset[str]
    on_delete: ForeignKeyModifications = "NO ACTION"
    on_update: ForeignKeyModifications = "NO ACTION"

    model_config = {
        "frozen": True,
    }


class CheckConstraint(BaseModel):
    check_condition: str

    model_config = {
        "frozen": True,
    }


class ExcludeConstraint(BaseModel):
    exclude_operator: str

    model_config = {
        "frozen": True,
    }


@dataclass
class DryRunAction:
    fn: Callable
    kwargs: dict[str, Any]


@dataclass
class DryRunComment:
    text: str
    previous_line: bool = False


def assert_is_safe_sql_identifier(identifier: str):
    """
    Check if the provided identifier is a safe SQL identifier. Since our code
    pulls these directly from the definitions, there shouldn't
    be any issues with SQL injection, but it's good to be safe.

    """
    is_valid = re_fullmatch(r"^[A-Za-z_][A-Za-z0-9_]*$", identifier) is not None
    if not is_valid:
        raise ValueError(f"{identifier} is not a valid SQL identifier.")


def format_sql_values(values: list[str]):
    """
    Safely formats string values for SQL insertion by escaping single quotes.

    """
    escaped_values = [
        value.replace("'", "''") for value in values
    ]  # Escaping single quotes in SQL
    formatted_values = ", ".join(f"'{value}'" for value in escaped_values)
    return formatted_values


def format_sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class DatabaseActions:
    """
    Track the actions that need to be executed to the database. Provides
    a shallow, typed ORM on top of the raw SQL commands that we'll execute
    through the active SQLite connection.

    This class manually builds up the SQL strings that will be executed against
    SQLite. We intentionally avoid using the ORM or variable-insertion modes
    here because most table-schema operations don't permit parameters to
    specify top-level SQL syntax. To keep things consistent, we'll use the
    same SQL string interpolation for all operations.

    """

    dry_run: bool
    """
    If True, the actions will be recorded but not executed. This is used
    internally within Iceaxe to generate a typehinted list of actions that will
    be inserted into the migration files without actually running the logic.

    """

    dry_run_actions: list[DryRunAction | DryRunComment]
    """
    A list of actions that will be executed. Each arg/kwarg passed to our action
    functions during the dryrun will be recorded here.

    """

    prod_sqls: list[str]
    """
    A list of SQL strings that will be executed against the database. This is
    only populated when dry_run is False.

    """

    def __init__(
        self,
        dry_run: bool = True,
        db_connection: DBConnection | None = None,
    ):
        self.dry_run = dry_run

        if not dry_run:
            if db_connection is None:
                raise ValueError(
                    "Must provide a db_connection when not in dry run mode."
                )

        self.dry_run_actions: list[DryRunAction | DryRunComment] = []
        self.db_connection = db_connection
        self.prod_sqls: list[str] = []

    async def add_table(self, table_name: str):
        """
        Create a new table in the database.

        """
        assert_is_safe_sql_identifier(table_name)
        table = QueryIdentifier(table_name)

        await self._record_signature(
            self.add_table,
            dict(table_name=table_name),
            f"""
            CREATE TABLE {table} (__iceaxe_placeholder INTEGER);
            """,
        )

    async def drop_table(self, table_name: str):
        """
        Delete a table and all its contents from the database. This is
        a destructive action, all data in the table will be lost.

        """
        assert_is_safe_sql_identifier(table_name)
        table = QueryIdentifier(table_name)

        await self._record_signature(
            self.drop_table,
            dict(table_name=table_name),
            f"""
            DROP TABLE {table}
            """,
        )

    async def add_column(
        self,
        table_name: str,
        column_name: str,
        explicit_data_type: ColumnType | None = None,
        explicit_data_is_list: bool = False,
        custom_data_type: str | None = None,
        nullable: bool = True,
        primary_key: bool = False,
        autoincrement: bool = False,
    ):
        """
        Add a new column to a table.

        :param table_name: The name of the table to add the column to.
        :param column_name: The name of the column to add.
        :param explicit_data_type: The explicit data type of the column.
        :param explicit_data_is_list: Whether the explicit data type is a list.
        :param custom_data_type: A custom data type for the column. SQLite stores
            unknown or enum-like types with text affinity.

        """

        if not explicit_data_type and not custom_data_type:
            raise ValueError(
                "Must provide either an explicit data type or a custom data type."
            )
        if explicit_data_type and custom_data_type:
            raise ValueError(
                "Cannot provide both an explicit data type and a custom data type."
            )

        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(column_name)

        # We only need to check the custom data type, since we know
        # the explicit data types come from the enum and are safe.
        if custom_data_type:
            assert_is_safe_sql_identifier(custom_data_type)

        table = QueryIdentifier(table_name)
        column = QueryIdentifier(column_name)

        column_type = self._get_column_type(
            explicit_data_type=explicit_data_type,
            explicit_data_is_list=explicit_data_is_list,
            custom_data_type=custom_data_type,
        )

        action_kwargs: dict[str, Any] = {
            "table_name": table_name,
            "column_name": column_name,
            "explicit_data_type": explicit_data_type,
            "explicit_data_is_list": explicit_data_is_list,
            "custom_data_type": custom_data_type,
        }
        if not nullable:
            action_kwargs["nullable"] = nullable
        if primary_key:
            action_kwargs["primary_key"] = primary_key
        if autoincrement:
            action_kwargs["autoincrement"] = autoincrement

        await self._record_signature(
            self.add_column,
            action_kwargs,
            f"""
            ALTER TABLE {table}
            ADD COLUMN {column} {column_type}
            """,
        )

        if not nullable and not primary_key:
            await self.add_not_null(table_name, column_name)

        if primary_key:
            await self.add_constraint(
                table_name=table_name,
                columns=[column_name],
                constraint=ConstraintType.PRIMARY_KEY,
                constraint_name=f"{table_name}_pkey",
            )

    async def drop_column(self, table_name: str, column_name: str):
        """
        Remove a column. This is a destructive action, all data in the column
        will be lost.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(column_name)

        table = QueryIdentifier(table_name)
        column = QueryIdentifier(column_name)

        await self._record_signature(
            self.drop_column,
            dict(table_name=table_name, column_name=column_name),
            f"""
            ALTER TABLE {table}
            DROP COLUMN {column}
            """,
        )

    async def rename_column(
        self, table_name: str, old_column_name: str, new_column_name: str
    ):
        """
        Rename a column in a table.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(old_column_name)
        assert_is_safe_sql_identifier(new_column_name)

        table = QueryIdentifier(table_name)
        old_column = QueryIdentifier(old_column_name)
        new_column = QueryIdentifier(new_column_name)

        await self._record_signature(
            self.rename_column,
            dict(
                table_name=table_name,
                old_column_name=old_column_name,
                new_column_name=new_column_name,
            ),
            f"""
            ALTER TABLE {table}
            RENAME COLUMN {old_column} TO {new_column}
            """,
        )

    async def modify_column_type(
        self,
        table_name: str,
        column_name: str,
        explicit_data_type: ColumnType | None = None,
        explicit_data_is_list: bool = False,
        custom_data_type: str | None = None,
        autocast: bool = False,
    ):
        """
        Modify the data type of a column. This does not inherently perform any data migrations
        of the column data types. It simply alters the table schema.

        :param table_name: The name of the table containing the column
        :param column_name: The name of the column to modify
        :param explicit_data_type: The new data type for the column
        :param explicit_data_is_list: Whether the column should be an array type
        :param custom_data_type: A custom SQL type string (mutually exclusive with explicit_data_type)
        :param autocast: If True, cast existing data while rebuilding the SQLite table.
                        Auto-generated migrations set this to True by default for type
                        changes that need explicit conversion, including strings to
                        numeric/boolean/date/time values and scalars to JSON lists.

        Example:
            # Auto-generated migration (autocast=True by default)
            await actor.modify_column_type(
                "products", "price", ColumnType.INTEGER, autocast=True
            )

            # Manual migration with custom control
            await actor.modify_column_type(
                "products", "price", ColumnType.INTEGER, autocast=False
            )
            # Then handle data conversion manually if needed

        """
        if not explicit_data_type and not custom_data_type:
            raise ValueError(
                "Must provide either an explicit data type or a custom data type."
            )
        if explicit_data_type and custom_data_type:
            raise ValueError(
                "Cannot provide both an explicit data type and a custom data type."
            )

        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(column_name)

        # We only need to check the custom data type, since we know
        # the explicit data types come from the enum and are safe.
        if custom_data_type:
            assert_is_safe_sql_identifier(custom_data_type)

        table = QueryIdentifier(table_name)
        column = QueryIdentifier(column_name)

        column_type = self._get_column_type(
            explicit_data_type=explicit_data_type,
            explicit_data_is_list=explicit_data_is_list,
            custom_data_type=custom_data_type,
        )

        # Build the SQL with optional USING clause for autocast
        sql = f"ALTER TABLE {table}\nALTER COLUMN {column} TYPE {column_type}"

        if autocast:
            # Add USING clause to cast the column to the new type
            cast_expression = self._get_autocast_expression(
                column_name=str(column),
                target_type=column_type,
                explicit_data_type=explicit_data_type,
                explicit_data_is_list=explicit_data_is_list,
                custom_data_type=custom_data_type,
            )
            sql += f"\nUSING {cast_expression}"

        if not self.dry_run and await self._sqlite_table_exists(table_name):
            columns = await self._sqlite_get_table_columns(table_name)
            for column_info in columns:
                if column_info["name"] == column_name:
                    column_info["type"] = column_type
            await self._sqlite_rebuild_table(
                table_name,
                columns=columns,
                copy_expressions={
                    column_name: self._sqlite_copy_expression(
                        column_name=column_name,
                        explicit_data_type=explicit_data_type,
                        explicit_data_is_list=explicit_data_is_list,
                        autocast=autocast,
                    )
                },
            )
            self.prod_sqls.append(
                f"-- rebuilt {table_name} to change {column_name} type"
            )
            return

        await self._record_signature(
            self.modify_column_type,
            dict(
                table_name=table_name,
                column_name=column_name,
                explicit_data_type=explicit_data_type,
                explicit_data_is_list=explicit_data_is_list,
                custom_data_type=custom_data_type,
                autocast=autocast,
            ),
            sql,
        )

    def _get_autocast_expression(
        self,
        column_name: str,
        target_type: str,
        explicit_data_type: ColumnType | None = None,
        explicit_data_is_list: bool = False,
        custom_data_type: str | None = None,
    ) -> str:
        """
        Generate an appropriate USING expression for casting a column to a new type.
        This is recorded for migration readability; SQLite runtime migrations use
        `_sqlite_copy_expression` while rebuilding the table.
        """
        if explicit_data_is_list:
            return f"json_array({column_name})"

        if custom_data_type:
            return f"CAST({column_name} AS TEXT)"

        if explicit_data_type:
            if explicit_data_type in [
                ColumnType.INTEGER,
                ColumnType.BIGINT,
                ColumnType.SMALLINT,
            ]:
                return f"CAST({column_name} AS INTEGER)"
            elif explicit_data_type == ColumnType.BOOLEAN:
                return f"CAST({column_name} AS INTEGER)"
            elif explicit_data_type in [
                ColumnType.DATE,
                ColumnType.TIMESTAMP_WITHOUT_TIME_ZONE,
                ColumnType.TIME_WITHOUT_TIME_ZONE,
            ]:
                return f"CAST({column_name} AS TEXT)"
            elif explicit_data_type in [ColumnType.JSON, ColumnType.JSONB]:
                return f"json({column_name})"
            else:
                return f"CAST({column_name} AS {self._get_column_type(explicit_data_type=explicit_data_type)})"

        return f"CAST({column_name} AS {target_type})"

    @overload
    async def add_constraint(
        self,
        table_name: str,
        columns: list[str],
        constraint: Literal[ConstraintType.FOREIGN_KEY],
        constraint_name: str,
        constraint_args: ForeignKeyConstraint,
    ): ...

    @overload
    async def add_constraint(
        self,
        table_name: str,
        columns: list[str],
        constraint: Literal[ConstraintType.PRIMARY_KEY]
        | Literal[ConstraintType.UNIQUE],
        constraint_name: str,
        constraint_args: None = None,
    ): ...

    @overload
    async def add_constraint(
        self,
        table_name: str,
        columns: list[str],
        constraint: Literal[ConstraintType.CHECK],
        constraint_name: str,
        constraint_args: CheckConstraint,
    ): ...

    async def add_constraint(
        self,
        table_name: str,
        columns: list[str],
        constraint: ConstraintType,
        constraint_name: str,
        constraint_args: BaseModel | None = None,
    ):
        """
        Adds a constraint to a table. This main entrypoint is used
        for all constraint types.

        :param table_name: The name of the table to add the constraint to.
        :param columns: The columns to link as part of the constraint.
        :param constraint: The type of constraint to add.
        :param constraint_name: The name of the constraint.
        :param constraint_args: The configuration parameters for the particular constraint
            type, if relevant.

        """
        assert_is_safe_sql_identifier(table_name)
        for column_name in columns:
            assert_is_safe_sql_identifier(column_name)

        table = QueryIdentifier(table_name)
        columns_formatted = ", ".join(str(QueryIdentifier(col)) for col in columns)
        constraint_identifier = QueryIdentifier(constraint_name)
        sql: str

        if constraint == ConstraintType.PRIMARY_KEY:
            sql = (
                f"-- SQLite rebuilds {table} to add PRIMARY KEY "
                f"{constraint_identifier} ({columns_formatted})"
            )
        elif constraint == ConstraintType.FOREIGN_KEY:
            if not isinstance(constraint_args, ForeignKeyConstraint):
                raise ValueError(
                    f"Constraint type FOREIGN_KEY must have ForeignKeyConstraint args, received: {constraint_args}"
                )

            assert_is_safe_sql_identifier(constraint_args.target_table)
            for column_name in constraint_args.target_columns:
                assert_is_safe_sql_identifier(column_name)

            target_table = QueryIdentifier(constraint_args.target_table)
            ref_cols_formatted = ", ".join(
                str(QueryIdentifier(col)) for col in constraint_args.target_columns
            )
            sql = (
                f"-- SQLite rebuilds {table} to add FOREIGN KEY "
                f"{constraint_identifier} ({columns_formatted}) "
                f"REFERENCES {target_table} ({ref_cols_formatted})"
            )
            if constraint_args.on_delete != "NO ACTION":
                sql += f" ON DELETE {constraint_args.on_delete}"
            if constraint_args.on_update != "NO ACTION":
                sql += f" ON UPDATE {constraint_args.on_update}"
        elif constraint == ConstraintType.UNIQUE:
            sql = (
                f"CREATE UNIQUE INDEX {constraint_identifier} "
                f"ON {table} ({columns_formatted})"
            )
        elif constraint == ConstraintType.CHECK:
            if not isinstance(constraint_args, CheckConstraint):
                raise ValueError(
                    f"Constraint type CHECK must have CheckConstraint args, received: {constraint_args}"
                )
            sql = (
                f"-- SQLite rebuilds {table} to add CHECK "
                f"{constraint_identifier} ({constraint_args.check_condition})"
            )
        else:
            raise ValueError("Unsupported constraint type")

        if not self.dry_run and await self._sqlite_table_exists(table_name):
            from iceaxe_sqlite.schemas.db_stubs import DBConstraint

            new_constraint = DBConstraint(
                table_name=table_name,
                columns=frozenset(columns),
                constraint_name=constraint_name,
                constraint_type=constraint,
                foreign_key_constraint=(
                    constraint_args
                    if isinstance(constraint_args, ForeignKeyConstraint)
                    else None
                ),
                check_constraint=(
                    constraint_args
                    if isinstance(constraint_args, CheckConstraint)
                    else None
                ),
            )
            existing_constraints = [
                existing
                for existing in await self._sqlite_existing_constraints(table_name)
                if existing.representation() != new_constraint.representation()
            ]
            await self._sqlite_rebuild_table(
                table_name,
                constraints=existing_constraints + [new_constraint],
            )
            self.prod_sqls.append(f"-- rebuilt {table_name} to add {constraint}")
            return

        sql += ";"
        await self._record_signature(
            self.add_constraint,
            dict(
                table_name=table_name,
                columns=columns,
                constraint=constraint,
                constraint_name=constraint_name,
                constraint_args=constraint_args,
            ),
            sql,
        )

    async def drop_constraint(
        self,
        table_name: str,
        constraint_name: str,
    ):
        """
        Deletes a constraint from a table.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(constraint_name)

        table = QueryIdentifier(table_name)
        constraint = QueryIdentifier(constraint_name)

        if not self.dry_run and await self._sqlite_table_exists(table_name):
            existing_constraints = [
                existing
                for existing in await self._sqlite_existing_constraints(table_name)
                if existing.constraint_name != constraint_name
            ]
            await self._sqlite_rebuild_table(
                table_name,
                constraints=existing_constraints,
            )
            self.prod_sqls.append(f"-- rebuilt {table_name} to drop {constraint_name}")
            return

        await self._record_signature(
            self.drop_constraint,
            dict(
                table_name=table_name,
                constraint_name=constraint_name,
            ),
            f"-- SQLite rebuilds {table} to drop constraint {constraint}",
        )

    async def add_index(
        self,
        table_name: str,
        columns: list[str],
        index_name: str,
    ):
        """
        Adds a new index to a table. Since this requires building up the augmentary data structures
        for more efficient search operations, this migration action can take some
        time on large tables.

        """
        assert_is_safe_sql_identifier(table_name)
        for column_name in columns:
            assert_is_safe_sql_identifier(column_name)

        table = QueryIdentifier(table_name)
        columns_formatted = ", ".join(str(QueryIdentifier(col)) for col in columns)
        sql = f"CREATE INDEX {index_name} ON {table} ({columns_formatted});"
        await self._record_signature(
            self.add_index,
            dict(
                table_name=table_name,
                columns=columns,
                index_name=index_name,
            ),
            sql,
        )

    async def drop_index(
        self,
        table_name: str,
        index_name: str,
    ):
        """
        Deletes an index from a table.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(index_name)

        index = QueryIdentifier(index_name)

        sql = f"DROP INDEX {index};"
        await self._record_signature(
            self.drop_index,
            dict(
                table_name=table_name,
                index_name=index_name,
            ),
            sql,
        )

    async def add_not_null(self, table_name: str, column_name: str):
        """
        Requires data inserted into a column to be non-null.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(column_name)

        table = QueryIdentifier(table_name)
        column = QueryIdentifier(column_name)

        if not self.dry_run and await self._sqlite_table_exists(table_name):
            columns = await self._sqlite_get_table_columns(table_name)
            for column_info in columns:
                if column_info["name"] == column_name:
                    column_info["notnull"] = True
            await self._sqlite_rebuild_table(table_name, columns=columns)
            self.prod_sqls.append(
                f"-- rebuilt {table_name} to set {column_name} NOT NULL"
            )
            return

        await self._record_signature(
            self.add_not_null,
            dict(table_name=table_name, column_name=column_name),
            f"""
            ALTER TABLE {table}
            ALTER COLUMN {column}
            SET NOT NULL
            """,
        )

    async def drop_not_null(self, table_name: str, column_name: str):
        """
        Removes the non-null constraint from a column, which allows new values
        to be inserted as NULL.

        """
        assert_is_safe_sql_identifier(table_name)
        assert_is_safe_sql_identifier(column_name)

        table = QueryIdentifier(table_name)
        column = QueryIdentifier(column_name)

        if not self.dry_run and await self._sqlite_table_exists(table_name):
            columns = await self._sqlite_get_table_columns(table_name)
            for column_info in columns:
                if column_info["name"] == column_name:
                    column_info["notnull"] = False
            await self._sqlite_rebuild_table(table_name, columns=columns)
            self.prod_sqls.append(
                f"-- rebuilt {table_name} to drop {column_name} NOT NULL"
            )
            return

        await self._record_signature(
            self.drop_not_null,
            dict(table_name=table_name, column_name=column_name),
            f"""
            ALTER TABLE {table}
            ALTER COLUMN {column}
            DROP NOT NULL
            """,
        )

    async def add_type(self, type_name: str, values: list[str]):
        """
        SQLite has no standalone enum type. Values are stored in TEXT columns,
        so this is a no-op outside dry runs.

        """
        assert_is_safe_sql_identifier(type_name)

        if not self.dry_run:
            self.prod_sqls.append(f"-- SQLite stores enum {type_name} as TEXT")
            return

        await self._record_signature(
            self.add_type,
            dict(type_name=type_name, values=values),
            f"-- SQLite stores enum {type_name} as TEXT",
        )

    async def add_type_values(self, type_name: str, values: list[str]):
        """
        SQLite has no standalone enum type, so this is a no-op outside dry runs.

        """
        assert_is_safe_sql_identifier(type_name)
        if not self.dry_run:
            self.prod_sqls.append(
                f"-- SQLite enum {type_name} values are application-level"
            )
            return
        await self._record_signature(
            self.add_type_values,
            dict(type_name=type_name, values=values),
            f"-- SQLite enum {type_name} values are application-level",
        )

    async def drop_type_values(
        self,
        type_name: str,
        values: list[str],
        target_columns: list[tuple[str, str]],
    ):
        """
        Removes enum members from Iceaxe's SQLite compatibility metadata. SQLite
        stores enum-like values in TEXT columns, so existing table data is not
        rewritten or constrained by this action.

        :param type_name: The name of the enum type to drop values from.
        :param values: The values to drop from the enum type.
        :param target_columns: Specified tuples of (table_name, column_name) pairs that
        should be migrated to the new enum value.

        """
        assert_is_safe_sql_identifier(type_name)
        for table_name, column_name in target_columns:
            assert_is_safe_sql_identifier(table_name)
            assert_is_safe_sql_identifier(column_name)

        if not self.dry_run:
            self.prod_sqls.append(
                f"-- SQLite enum {type_name} values are application-level"
            )
            return

        await self._record_signature(
            self.drop_type_values,
            dict(type_name=type_name, values=values, target_columns=target_columns),
            f"-- SQLite enum {type_name} values are application-level",
        )

    async def drop_type(self, type_name: str):
        """
        SQLite has no standalone enum type, so this is a no-op outside dry runs.

        """
        assert_is_safe_sql_identifier(type_name)
        if not self.dry_run:
            self.prod_sqls.append(f"-- SQLite enum {type_name} has no standalone type")
            return
        await self._record_signature(
            self.drop_type,
            dict(type_name=type_name),
            f"-- SQLite enum {type_name} has no standalone type",
        )

    def _get_column_type(
        self,
        explicit_data_type: ColumnType | None = None,
        explicit_data_is_list: bool = False,
        custom_data_type: str | None = None,
    ) -> str:
        if explicit_data_is_list:
            return "json"
        if explicit_data_type:
            sqlite_type_map = {
                ColumnType.SERIAL: "integer",
                ColumnType.BIGSERIAL: "integer",
                ColumnType.SMALLSERIAL: "integer",
                ColumnType.BYTEA: "blob",
                ColumnType.JSONB: "json",
                ColumnType.TSVECTOR: "text",
                ColumnType.TSQUERY: "text",
            }
            return sqlite_type_map.get(explicit_data_type, explicit_data_type.value)
        elif custom_data_type:
            return "text"
        else:
            raise ValueError(
                "Must provide either an explicit data type or a custom data type."
            )

    def _sqlite_copy_expression(
        self,
        *,
        column_name: str,
        explicit_data_type: ColumnType | None,
        explicit_data_is_list: bool,
        autocast: bool,
    ) -> str:
        column = QueryIdentifier(column_name)
        if explicit_data_is_list:
            return f"json_array({column})"

        if not autocast or explicit_data_type is None:
            return str(column)

        if explicit_data_type in (
            ColumnType.INTEGER,
            ColumnType.BIGINT,
            ColumnType.SMALLINT,
        ):
            return f"CAST({column} AS INTEGER)"
        if explicit_data_type in (
            ColumnType.REAL,
            ColumnType.DOUBLE_PRECISION,
            ColumnType.NUMERIC,
            ColumnType.DECIMAL,
        ):
            return f"CAST({column} AS REAL)"
        if explicit_data_type == ColumnType.BOOLEAN:
            return (
                f"CASE "
                f"WHEN {column} IS NULL THEN NULL "
                f"WHEN lower(CAST({column} AS TEXT)) IN ('true', 't', '1', 'yes') THEN 1 "
                f"WHEN lower(CAST({column} AS TEXT)) IN ('false', 'f', '0', 'no') THEN 0 "
                f"ELSE CAST({column} AS INTEGER) "
                f"END"
            )

        return str(column)

    async def _sqlite_table_exists(self, table_name: str) -> bool:
        if self.db_connection is None:
            return False

        rows = await self.db_connection.conn.fetch(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            table_name,
        )
        return bool(rows)

    async def _sqlite_get_table_columns(self, table_name: str) -> list[dict[str, Any]]:
        if self.db_connection is None:
            return []

        rows = await self.db_connection.conn.fetch(
            f"PRAGMA table_info({QueryIdentifier(table_name)})"
        )
        return [
            {
                "name": row["name"],
                "type": row["type"] or "text",
                "notnull": bool(row["notnull"]),
                "default": row["dflt_value"],
                "pk": int(row["pk"] or 0),
            }
            for row in rows
            if row["name"] != "__iceaxe_placeholder"
        ]

    async def _sqlite_get_create_sql(self, table_name: str) -> str | None:
        if self.db_connection is None:
            return None

        rows = await self.db_connection.conn.fetch(
            """
            SELECT sql
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            table_name,
        )
        return rows[0]["sql"] if rows else None

    async def _sqlite_existing_constraints(self, table_name: str) -> list[DBConstraint]:
        from iceaxe_sqlite.schemas.db_stubs import DBConstraint

        columns = await self._sqlite_get_table_columns(table_name)
        constraints: list[DBConstraint] = []

        pk_columns = [
            column["name"]
            for column in sorted(columns, key=lambda item: item["pk"])
            if column["pk"]
        ]
        if pk_columns:
            constraints.append(
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(pk_columns),
                    constraint_name=DBConstraint.new_constraint_name(
                        table_name, pk_columns, ConstraintType.PRIMARY_KEY
                    ),
                    constraint_type=ConstraintType.PRIMARY_KEY,
                )
            )

        if self.db_connection is None:
            return constraints

        fk_rows = await self.db_connection.conn.fetch(
            f"PRAGMA foreign_key_list({QueryIdentifier(table_name)})"
        )
        fk_groups: dict[int, list[Any]] = {}
        for row in fk_rows:
            fk_groups.setdefault(row["id"], []).append(row)

        for group in fk_groups.values():
            group = sorted(group, key=lambda row: row["seq"])
            source_columns = [row["from"] for row in group]
            target_columns = frozenset(row["to"] for row in group)
            first = group[0]
            constraints.append(
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(source_columns),
                    constraint_name=DBConstraint.new_constraint_name(
                        table_name, source_columns, ConstraintType.FOREIGN_KEY
                    ),
                    constraint_type=ConstraintType.FOREIGN_KEY,
                    foreign_key_constraint=ForeignKeyConstraint(
                        target_table=first["table"],
                        target_columns=target_columns,
                        on_delete=first["on_delete"] or "NO ACTION",
                        on_update=first["on_update"] or "NO ACTION",
                    ),
                )
            )

        index_rows = await self.db_connection.conn.fetch(
            f"PRAGMA index_list({QueryIdentifier(table_name)})"
        )
        for row in index_rows:
            if not row["unique"] or row["origin"] == "pk":
                continue
            index_info = await self.db_connection.conn.fetch(
                f"PRAGMA index_info({QueryIdentifier(row['name'])})"
            )
            index_columns = [info["name"] for info in index_info]
            constraints.append(
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(index_columns),
                    constraint_name=row["name"],
                    constraint_type=ConstraintType.UNIQUE,
                )
            )

        return constraints

    async def _sqlite_existing_indexes(self, table_name: str) -> list[DBConstraint]:
        from iceaxe_sqlite.schemas.db_stubs import DBConstraint

        if self.db_connection is None:
            return []

        index_rows = await self.db_connection.conn.fetch(
            f"PRAGMA index_list({QueryIdentifier(table_name)})"
        )
        indexes: list[DBConstraint] = []
        for row in index_rows:
            if row["unique"] or row["origin"] == "pk":
                continue
            index_info = await self.db_connection.conn.fetch(
                f"PRAGMA index_info({QueryIdentifier(row['name'])})"
            )
            index_columns = [info["name"] for info in index_info]
            indexes.append(
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(index_columns),
                    constraint_name=row["name"],
                    constraint_type=ConstraintType.INDEX,
                )
            )
        return indexes

    def _sqlite_format_constraint(self, constraint: DBConstraint) -> str:
        columns = ", ".join(
            str(QueryIdentifier(column)) for column in sorted(constraint.columns)
        )
        constraint_name = QueryIdentifier(constraint.constraint_name)

        if constraint.constraint_type == ConstraintType.PRIMARY_KEY:
            return f"CONSTRAINT {constraint_name} PRIMARY KEY ({columns})"
        if constraint.constraint_type == ConstraintType.UNIQUE:
            return f"CONSTRAINT {constraint_name} UNIQUE ({columns})"
        if constraint.constraint_type == ConstraintType.CHECK:
            if constraint.check_constraint is None:
                raise ValueError("CHECK constraints require check_constraint")
            return (
                f"CONSTRAINT {constraint_name} "
                f"CHECK ({constraint.check_constraint.check_condition})"
            )
        if constraint.constraint_type == ConstraintType.FOREIGN_KEY:
            if constraint.foreign_key_constraint is None:
                raise ValueError(
                    "FOREIGN KEY constraints require foreign_key_constraint"
                )
            target = constraint.foreign_key_constraint
            target_table = QueryIdentifier(target.target_table)
            target_columns = ", ".join(
                str(QueryIdentifier(column)) for column in sorted(target.target_columns)
            )
            sql = (
                f"CONSTRAINT {constraint_name} FOREIGN KEY ({columns}) "
                f"REFERENCES {target_table} ({target_columns})"
            )
            if target.on_delete != "NO ACTION":
                sql += f" ON DELETE {target.on_delete}"
            if target.on_update != "NO ACTION":
                sql += f" ON UPDATE {target.on_update}"
            return sql

        raise ValueError(f"Unsupported table constraint: {constraint.constraint_type}")

    async def _sqlite_rebuild_table(
        self,
        table_name: str,
        *,
        columns: list[dict[str, Any]] | None = None,
        constraints: list[DBConstraint] | None = None,
        indexes: list[DBConstraint] | None = None,
        copy_expressions: dict[str, str] | None = None,
    ):
        if self.db_connection is None:
            raise ValueError("Cannot rebuild a SQLite table without a database session")

        if not await self._sqlite_table_exists(table_name):
            return

        columns = columns or await self._sqlite_get_table_columns(table_name)
        constraints = constraints or await self._sqlite_existing_constraints(table_name)
        indexes = indexes or await self._sqlite_existing_indexes(table_name)

        temp_table_name = f"__iceaxe_tmp_{table_name}"
        table = QueryIdentifier(table_name)
        temp_table = QueryIdentifier(temp_table_name)

        column_sqls: list[str] = []
        for column in columns:
            column_sql = f"{QueryIdentifier(column['name'])} {column['type'] or 'text'}"
            if column["notnull"] and not column["pk"]:
                column_sql += " NOT NULL"
            if column["default"] is not None:
                column_sql += f" DEFAULT {column['default']}"
            column_sqls.append(column_sql)

        constraint_sqls = [
            self._sqlite_format_constraint(constraint)
            for constraint in constraints
            if constraint.constraint_type != ConstraintType.INDEX
        ]

        create_sql = (
            f"CREATE TABLE {temp_table} ("
            + ", ".join(column_sqls + constraint_sqls)
            + ")"
        )
        LOGGER.debug(f"Rebuilding SQLite table {table_name}: {create_sql}")
        await self.db_connection.conn.execute(create_sql)

        column_names = [column["name"] for column in columns]
        if column_names:
            columns_formatted = ", ".join(
                str(QueryIdentifier(column)) for column in column_names
            )
            copy_expressions = copy_expressions or {}
            select_formatted = ", ".join(
                copy_expressions.get(column, str(QueryIdentifier(column)))
                for column in column_names
            )
            await self.db_connection.conn.execute(
                f"""
                INSERT INTO {temp_table} ({columns_formatted})
                SELECT {select_formatted}
                FROM {table}
                """
            )

        await self.db_connection.conn.execute(f"DROP TABLE {table}")
        await self.db_connection.conn.execute(
            f"ALTER TABLE {temp_table} RENAME TO {table}"
        )

        for index in indexes:
            if index.constraint_type == ConstraintType.INDEX:
                await self.add_index(
                    table_name,
                    columns=list(index.columns),
                    index_name=index.constraint_name,
                )

    async def finalize(self):
        """
        Clean up SQLite placeholder columns created when a migration starts with
        an empty table and adds columns incrementally.
        """
        if self.dry_run or self.db_connection is None:
            return

        table_rows = await self.db_connection.conn.fetch(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            """
        )
        for row in table_rows:
            table_name = row["name"]
            raw_columns = await self.db_connection.conn.fetch(
                f"PRAGMA table_info({QueryIdentifier(table_name)})"
            )
            column_names = [column["name"] for column in raw_columns]
            if "__iceaxe_placeholder" in column_names and len(column_names) > 1:
                await self.db_connection.conn.execute(
                    f"""
                    ALTER TABLE {QueryIdentifier(table_name)}
                    DROP COLUMN {QueryIdentifier("__iceaxe_placeholder")}
                    """
                )

    async def _record_signature(
        self,
        action: Callable,
        kwargs: dict[str, Any],
        sql: str | list[str],
    ):
        """
        If we are doing a dry-run through the migration, only record the method
        signature that was provided. Otherwise if we're actually executing the
        migration, record the SQL that was generated.

        """
        # Validate that the kwargs can populate all of the action signature arguments
        # that are not optional, and that we don't provide any kwargs that aren't specified
        # in the action signature
        # Get the signature of the action
        sig = signature(action)
        parameters = sig.parameters

        # Check for required arguments not supplied
        missing_args = [
            name
            for name, param in parameters.items()
            if param.default is Parameter.empty and name not in kwargs
        ]
        if missing_args:
            raise ValueError(f"Missing required arguments: {missing_args}")

        # Check for extraneous arguments in kwargs
        extraneous_args = [key for key in kwargs if key not in parameters]
        if extraneous_args:
            raise ValueError(f"Extraneous arguments provided: {extraneous_args}")

        if self.dry_run:
            self.dry_run_actions.append(
                DryRunAction(
                    fn=action,
                    kwargs=kwargs,
                )
            )
        else:
            if self.db_connection is None:
                raise ValueError("Cannot execute migration without a database session")

            sql_list = [sql] if isinstance(sql, str) else sql
            for sql_query in sql_list:
                LOGGER.debug(f"Executing migration SQL: {sql_query}")

                self.prod_sqls.append(sql_query)

                try:
                    await self.db_connection.conn.execute(sql_query)
                except Exception as e:
                    # Default errors typically don't include context on the failing SQL
                    LOGGER.error(f"Error executing migration SQL: {sql_query}")
                    raise e

    def add_comment(self, text: str, previous_line: bool = False):
        """
        Only used in dry-run mode to record a code-based comment that should
        be added to the migration file.

        """
        if self.dry_run:
            self.dry_run_actions.append(
                DryRunComment(text=text, previous_line=previous_line)
            )
