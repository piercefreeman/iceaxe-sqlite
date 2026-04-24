from unittest.mock import AsyncMock, patch

import pytest

try:
    from iceaxe_sqlite.mountaineer.config import DatabaseConfig
    from iceaxe_sqlite.mountaineer.dependencies.core import get_db_connection
except ImportError as exc:
    pytest.skip(
        f"Mountaineer integration is unavailable for this dependency set: {exc}",
        allow_module_level=True,
    )

from iceaxe_sqlite.session import DBConnection
from iceaxe_sqlite.sqlite import AsyncSQLiteConnection


@pytest.fixture(autouse=True)
def mock_db_connect(mock_connection: AsyncMock):
    with patch(
        "iceaxe_sqlite.mountaineer.dependencies.core.connect", new_callable=AsyncMock
    ) as mock:
        mock.return_value = mock_connection

        yield mock


@pytest.fixture
def mock_config():
    return DatabaseConfig(
        SQLITE_DATABASE="test.db",
    )


@pytest.fixture
def mock_connection():
    conn = AsyncMock(spec=AsyncSQLiteConnection)
    conn.close = AsyncMock()
    conn.dsn = "sqlite:///test.db"

    return conn


@pytest.mark.asyncio
async def test_get_db_connection_closes_after_yield(
    mock_config: DatabaseConfig,
    mock_connection: AsyncMock,
    mock_db_connect: AsyncMock,
):
    mock_db_connect.return_value = mock_connection

    # Get the generator
    db_gen = get_db_connection(mock_config)

    # Get the connection
    connection = await anext(db_gen)  # noqa: F821

    assert isinstance(connection, DBConnection)
    assert connection.conn == mock_connection
    mock_db_connect.assert_called_once_with(mock_config.SQLITE_DATABASE)

    # Simulate the end of the generator's scope
    try:
        await db_gen.aclose()
    except StopAsyncIteration:
        pass

    mock_connection.close.assert_called_once()
