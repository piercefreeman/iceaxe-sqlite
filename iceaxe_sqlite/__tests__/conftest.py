import logging

import pytest
import pytest_asyncio

from iceaxe_sqlite.base import DBModelMetaclass
from iceaxe_sqlite.session import DBConnection
from iceaxe_sqlite.sqlite import connect

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@pytest_asyncio.fixture
async def db_connection():
    """
    Create an isolated in-memory SQLite database connection.
    """
    conn = DBConnection(await connect(":memory:"))

    # Drop all tables first to ensure clean state
    known_tables = [
        "artifactdemo",
        "userdemo",
        "complexdemo",
        "article",
        "employee",
        "department",
        "projectassignment",
        "employeemetadata",
        "functiondemomodel",
        "demomodela",
        "demomodelb",
        "jsondemo",
        "pydanticjsondemo",
        "complextypedemo",
    ]
    for table in known_tables:
        await conn.conn.execute(f"DROP TABLE IF EXISTS {table}", timeout=30.0)

    # Create tables
    await conn.conn.execute(
        """
        CREATE TABLE IF NOT EXISTS userdemo (
            id INTEGER PRIMARY KEY,
            name TEXT,
            email TEXT
        )
    """,
        timeout=30.0,
    )

    await conn.conn.execute(
        """
        CREATE TABLE IF NOT EXISTS artifactdemo (
            id INTEGER PRIMARY KEY,
            title TEXT,
            user_id INT REFERENCES userdemo(id)
        )
    """,
        timeout=30.0,
    )

    await conn.conn.execute(
        """
        CREATE TABLE IF NOT EXISTS complexdemo (
            id INTEGER PRIMARY KEY,
            string_list JSON,
            json_data JSON
        )
    """,
        timeout=30.0,
    )

    await conn.conn.execute(
        """
        CREATE TABLE IF NOT EXISTS article (
            id INTEGER PRIMARY KEY,
            title TEXT,
            content TEXT,
            summary TEXT
        )
    """,
        timeout=30.0,
    )

    # Create each index separately to handle errors better
    yield conn

    # Drop all tables after tests
    for table in known_tables:
        await conn.conn.execute(f"DROP TABLE IF EXISTS {table}", timeout=30.0)

    await conn.conn.close()


@pytest_asyncio.fixture()
async def indexed_db_connection(db_connection: DBConnection):
    await db_connection.conn.execute(
        "CREATE INDEX IF NOT EXISTS article_title_idx ON article (title)",
        timeout=30.0,
    )
    await db_connection.conn.execute(
        "CREATE INDEX IF NOT EXISTS article_content_idx ON article (content)",
        timeout=30.0,
    )
    await db_connection.conn.execute(
        "CREATE INDEX IF NOT EXISTS article_summary_idx ON article (summary)",
        timeout=30.0,
    )

    yield db_connection


@pytest_asyncio.fixture(autouse=True)
async def clear_table(db_connection):
    for table in ("artifactdemo", "complexdemo", "article", "userdemo"):
        await db_connection.conn.execute(f"DELETE FROM {table}", timeout=30.0)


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


@pytest.fixture
def clear_registry():
    current_registry = DBModelMetaclass._registry
    DBModelMetaclass._registry = []

    try:
        yield
    finally:
        DBModelMetaclass._registry = current_registry
