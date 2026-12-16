"""Chunked id lists for the ``IN (...)`` lookups the db mixins build.

``_SQLITE_BATCH_SIZE`` keeps one parameter list well under SQLite's variable
limit (999 on older builds). The events, recordings and false-positive mixins
all chunk the same way; sharing the helper here means the size and the chunk
order cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice

_SQLITE_BATCH_SIZE = 400


def batched(values: Iterable[int]) -> Iterator[list[int]]:
    """Yield consecutive slices of ``_SQLITE_BATCH_SIZE`` values.

    Batches are produced one at a time, so a large id list is not copied into
    every slice before the caller starts deleting.
    """
    iterator = iter(values)
    while batch := list(islice(iterator, _SQLITE_BATCH_SIZE)):
        yield batch
