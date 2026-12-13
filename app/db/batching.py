"""Chunked id lists for the ``IN (...)`` lookups the db mixins build.

``_SQLITE_BATCH_SIZE`` keeps one parameter list well under SQLite's variable
limit (999 on older builds). The events, recordings and false-positive mixins
all chunk the same way; sharing the helper here means the size and the chunk
order cannot drift apart.
"""

from __future__ import annotations

_SQLITE_BATCH_SIZE = 400


def batched(values: list[int]) -> list[list[int]]:
    """Split ``values`` into consecutive slices of ``_SQLITE_BATCH_SIZE``."""
    return [values[index:index + _SQLITE_BATCH_SIZE] for index in range(0, len(values), _SQLITE_BATCH_SIZE)]
