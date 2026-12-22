"""The waiting readings on Home Assistant's own disk, so that a power cut loses a minute at most."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from .buffer import Batch
from .store import Series


class Journal:
    """A file of batches, each after a line that names the series met since the last one."""

    def __init__(self, path: Path, limit: int) -> None:
        """Keep up to about `limit` bytes; what comes after that waits in memory only."""
        self._path = path
        self._limit = limit
        self._named = 0

    def append(self, known: Sequence[Series], batch: Batch) -> None:
        """Add a batch, and return once it is on the disk. `batch.series` index `known`."""
        with self._path.open("ab") as file:
            if file.tell() > self._limit:
                return
            head = {"series": known[self._named :], "count": len(batch.series)}
            file.write(json.dumps(head).encode() + b"\n")
            for column in (batch.series, batch.at, batch.value):
                file.write(column.tobytes())
            file.flush()
            os.fsync(file.fileno())
        self._named = len(known)

    def restore(
        self, number: Callable[[Series], int], add: Callable[[int, float, float], None]
    ) -> None:
        """Hand back what the file holds, up to where a power cut may have broken it off.

        `number` must number the series from 0, as they come.
        """
        if not self._path.exists():
            return
        end = 0
        with self._path.open("rb") as file:
            while line := file.readline():
                try:
                    head = json.loads(line)
                    batch = Batch()
                    for column in (batch.series, batch.at, batch.value):
                        column.frombytes(file.read(head["count"] * column.itemsize))
                        if len(column) != head["count"]:
                            raise ValueError
                except ValueError:
                    break
                for source, device, quantity, name, spaces in head["series"]:
                    number(Series(source, device, quantity, name, spaces and tuple(spaces)))
                    self._named += 1
                for reading in zip(batch.series, batch.at, batch.value, strict=True):
                    add(*reading)
                end = file.tell()
        os.truncate(self._path, end)

    def clear(self) -> None:
        """Forget everything: it is in the database."""
        self._path.unlink(missing_ok=True)
        self._named = 0
