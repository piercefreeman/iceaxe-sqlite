import pytest

pytest.skip(
    "Raw driver benchmark is not applicable to the SQLite test backend",
    allow_module_level=True,
)
