"""Does this table not exist, or could it only not be opened?

``spark.table(name)`` raises in both cases. Code that goes on without a table that was
never built must not go on when the catalog timed out, a permission is missing or a
metadata file cannot be read: whatever it builds then lacks that table's data, and
nothing says so.

A view adds a third case. When a table *below* the view is gone, Spark reports
``TABLE_OR_VIEW_NOT_FOUND`` as well, although the view itself exists and is broken.
The error names the relation it did not find, and :func:`is_absent` compares it with
the one that was asked for.
"""
from __future__ import annotations

import re
from typing import List

_ERROR_CLASSES = ("TABLE_OR_VIEW_NOT_FOUND", "SCHEMA_NOT_FOUND")
_MARKERS = _ERROR_CLASSES + ("NoSuchNamespace", "NoSuchTable", "NoSuchView")


def is_not_found(exc: BaseException) -> bool:
    """True when the error says that some table, view or namespace does not exist."""
    get = getattr(exc, "getErrorClass", None)
    error_class = (get() if callable(get) else None) or ""
    return error_class in _ERROR_CLASSES or any(marker in str(exc) for marker in _MARKERS)


def _parts(name: str) -> List[str]:
    """`a`.`b.c`.d -> ["a", "b.c", "d"]"""
    return [quoted.replace("``", "`") if quoted else plain
            for quoted, plain in re.findall(r"`((?:[^`]|``)+)`|([^`.]+)", name)]


def is_absent(exc: BaseException, full_name: str) -> bool:
    """True when the error, raised on opening `full_name`, says that `full_name` itself
    does not exist. False for every other failure, among them a view whose underlying
    table is missing."""
    if not is_not_found(exc):
        return False
    get = getattr(exc, "getMessageParameters", None)
    missing = ((get() if callable(get) else None) or {}).get("relationName")
    # no relation named: the namespace is missing, and the object with it
    return missing is None or _parts(missing) == _parts(full_name)
