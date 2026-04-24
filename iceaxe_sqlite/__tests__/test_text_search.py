import pytest

pytest.skip(
    "Full-text-search helpers are not part of the SQLite backend",
    allow_module_level=True,
)
