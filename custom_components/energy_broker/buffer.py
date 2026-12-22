"""Readings waiting to be written, in 18 bytes each."""

from __future__ import annotations

from array import array
from collections import deque
from dataclasses import dataclass, field

BATCH = 5000


@dataclass(slots=True)
class Batch:
    """Up to `BATCH` readings, column by column."""

    series: array[int] = field(default_factory=lambda: array("H"))
    at: array[float] = field(default_factory=lambda: array("d"))
    value: array[float] = field(default_factory=lambda: array("d"))


class Buffer:
    """Readings in order of arrival. Past `limit`, the oldest make room."""

    def __init__(self, limit: int) -> None:
        """Start empty."""
        self._limit = limit
        self._batches: deque[Batch] = deque()
        self._open = False
        self._count = 0
        self.lost = 0

    def __len__(self) -> int:
        """How many readings wait."""
        return self._count

    def add(self, series: int, at: float, value: float) -> None:
        """Keep one reading."""
        if not self._open or len(self._batches[-1].series) >= BATCH:
            self._batches.append(Batch())
            self._open = True
        batch = self._batches[-1]
        batch.series.append(series)
        batch.at.append(at)
        batch.value.append(value)
        self._count += 1
        if self._count > self._limit:
            self.lost += self._remove_oldest()

    def oldest(self) -> Batch | None:
        """Return the batch to write next. It takes no more readings, and stays until `written`."""
        if not self._batches:
            return None
        if len(self._batches) == 1:
            self._open = False
        return self._batches[0]

    def written(self, batch: Batch) -> None:
        """Forget a batch, unless it already made room for newer readings."""
        if self._batches and self._batches[0] is batch:
            self._remove_oldest()

    def _remove_oldest(self) -> int:
        size = len(self._batches.popleft().series)
        self._count -= size
        return size
