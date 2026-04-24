from typing import Any


class NoObjectFound(LookupError):
    """
    Query completed successfully but returned no rows for a `.one()` lookup.
    """

    def __init__(
        self, object_type: type[Any], sql_text: str, variables: tuple[Any, ...]
    ):
        self.object_type = object_type
        self.sql_text = sql_text
        self.variables = variables

        context = f"\nQuery: {sql_text}\nVariables: {variables}"
        super().__init__(f"No {object_type.__name__} object found.{context}")


class IceaxeQueryError(Exception):
    """
    Query error that adds Iceaxe context to the original database exception.
    """

    def __init__(
        self,
        original: Exception,
        sql_text: str,
        variables: tuple,
    ):
        self.original = original
        self.sql_text = sql_text
        self.variables = variables

        context = f"\nQuery: {sql_text}\nVariables: {variables}"
        message = f"{original}{context}"
        super().__init__(message)


def wrap_query_error(
    original: Exception,
    sql_text: str,
    variables: tuple,
) -> IceaxeQueryError:
    """Wrap a database error with query context."""
    return IceaxeQueryError(original, sql_text, variables)
