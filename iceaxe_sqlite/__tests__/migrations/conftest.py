import pytest_asyncio

from iceaxe_sqlite.session import DBConnection


@pytest_asyncio.fixture
async def clear_all_database_objects(db_connection: DBConnection):
    """
    Clear all database objects.

    """
    rows = await db_connection.conn.fetch(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        """
    )
    for row in rows:
        await db_connection.conn.execute(f'DROP TABLE IF EXISTS "{row["name"]}"')
