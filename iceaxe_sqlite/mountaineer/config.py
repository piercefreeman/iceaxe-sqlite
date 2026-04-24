from pydantic_settings import BaseSettings

from iceaxe_sqlite.modifications import MODIFICATION_TRACKER_VERBOSITY


class DatabaseConfig(BaseSettings):
    """
    Configuration settings for SQLite database connection.
    This class uses Pydantic's BaseSettings to manage environment-based configuration.
    """

    SQLITE_DATABASE: str = ":memory:"
    """
    Path to the SQLite database file. Use ":memory:" for an in-memory database.
    """

    ICEAXE_UNCOMMITTED_VERBOSITY: MODIFICATION_TRACKER_VERBOSITY | None = None
    """
    The verbosity level for uncommitted modifications.
    If set to None, uncommitted modifications will not be tracked.
    """
