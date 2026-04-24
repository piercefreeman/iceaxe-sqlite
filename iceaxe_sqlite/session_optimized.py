from __future__ import annotations

from typing import Any, Iterable, Sequence

from iceaxe_sqlite.alias_values import Alias


def _iter_table_fields(select_raw: Any) -> Iterable[tuple[str, bool]]:
    for field_name, field_info in select_raw.get_client_fields().items():
        if not field_info.exclude:
            yield field_name, field_info.is_json


def optimize_exec_casting(
    values: list[Any],
    select_raws: Sequence[Any],
    select_types: Sequence[tuple[bool, bool, bool]],
) -> list[Any]:
    result_all: list[Any] = []

    for value in values:
        row_values: list[Any] = []

        for select_raw, (
            raw_is_table,
            raw_is_column,
            raw_is_function_metadata,
        ) in zip(select_raws, select_types, strict=True):
            if raw_is_table:
                obj_dict: dict[str, Any] = {}
                all_none = True

                for field_name, is_json in _iter_table_fields(select_raw):
                    select_name = f"{select_raw.get_table_name()}_{field_name}"
                    try:
                        field_value = value[select_name]
                    except KeyError as exc:
                        raise KeyError(
                            f"Key '{select_name}' not found in value."
                        ) from exc

                    if field_value is not None:
                        all_none = False
                        if is_json:
                            field_value = select_raw.model_fields[
                                field_name
                            ].from_db_value(field_value)

                    obj_dict[field_name] = field_value

                row_values.append(None if all_none else select_raw(**obj_dict))
                continue

            if raw_is_column:
                table_name = select_raw.root_model.get_table_name()
                column_name = select_raw.key
                select_name = f"{table_name}_{column_name}"
                try:
                    item = value[select_name]
                except KeyError as exc:
                    raise KeyError(f"Key '{select_name}' not found in value.") from exc

                if item is not None and select_raw.field_definition.is_json:
                    item = select_raw.field_definition.from_db_value(item)
                row_values.append(item)
                continue

            if raw_is_function_metadata:
                try:
                    row_values.append(value[select_raw.local_name])
                except KeyError as exc:
                    raise KeyError(
                        f"Key '{select_raw.local_name}' not found in value."
                    ) from exc
                continue

            if isinstance(select_raw, Alias):
                try:
                    row_values.append(value[select_raw.name])
                except KeyError as exc:
                    raise KeyError(
                        f"Key '{select_raw.name}' not found in value."
                    ) from exc
                continue

            raise TypeError(f"Unsupported select value: {select_raw!r}")

        result_all.append(row_values[0] if len(row_values) == 1 else tuple(row_values))

    return result_all
