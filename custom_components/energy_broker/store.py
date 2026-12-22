"""The energy database on the NAS."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

import asyncpg

from .buffer import Batch

# What a database that is away, restarting or refusing raises.
UNAVAILABLE = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)

ROWS_AT_ONCE = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source   text NOT NULL,       -- who measured it: 'span_local', 'span_cloud', 'opower'
    device   text NOT NULL,       -- 'MAIN 40', 'MAIN 16', 'SMUD', 'PG&E'
    quantity text NOT NULL,       -- 'circuit 21/23 meter/active-power', 'circuit-21', 'grid'
    name     text,                -- the circuit's name in the SPAN app
    spaces   smallint[],          -- its breaker spaces, the same in every source
    UNIQUE (source, device, quantity)
);

-- Every number a panel publishes, as it arrives. A panel publishes changes only,
-- so a value holds until the next one.
CREATE TABLE IF NOT EXISTS reading (
    at        timestamptz      NOT NULL,   -- arrival at Home Assistant
    series_id integer          NOT NULL REFERENCES series,
    value     double precision NOT NULL,
    PRIMARY KEY (series_id, at)
) WITH (
    tsdb.hypertable,
    tsdb.partition_column = 'at',
    tsdb.chunk_interval = '1 day',
    tsdb.segmentby = 'series_id',
    tsdb.orderby = 'at'
);

-- Energy over an interval. Minutes and hours describe the same time twice, so a
-- total must always choose one `seconds`.
CREATE TABLE IF NOT EXISTS energy (
    start     timestamptz NOT NULL,
    seconds   integer     NOT NULL,
    series_id integer     NOT NULL REFERENCES series,
    wh_in     real        NOT NULL,   -- used, or taken from the grid, or into the battery
    wh_out    real,                   -- the reverse direction; null for a one-way flow
    PRIMARY KEY (series_id, seconds, start)
) WITH (
    tsdb.hypertable,
    tsdb.partition_column = 'start',
    tsdb.chunk_interval = '1 month',
    tsdb.segmentby = 'series_id, seconds',
    tsdb.orderby = 'start'
);
"""


class Series(NamedTuple):
    """One measured quantity."""

    source: str
    device: str
    quantity: str
    name: str | None = None
    spaces: tuple[int, ...] | None = None


class Interval(NamedTuple):
    """Energy over one interval."""

    quantity: str
    start: datetime
    seconds: int
    wh_in: float
    wh_out: float | None


class Store:
    """The database. Connects when first used, and again after it was away."""

    def __init__(self, settings: Mapping[str, Any]) -> None:
        """Take the connection's settings."""
        self._settings = settings
        self._pool: asyncpg.Pool[Any] | None = None
        self._ids: dict[Series, int] = {}

    async def _db(self) -> asyncpg.Pool[Any]:
        if self._pool is None:
            pool = await asyncpg.create_pool(
                **self._settings,
                # Without this asyncpg looks for certificates on disk, in the event loop.
                ssl=False,
                timeout=10,
                command_timeout=60,
                min_size=1,
                max_size=2,
            )
            try:
                await pool.execute(SCHEMA)
            except BaseException:
                pool.terminate()
                raise
            self._pool = pool
        return self._pool

    async def open(self) -> None:
        """Connect now, and create the tables where they are missing."""
        await self._db()

    async def close(self) -> None:
        """Disconnect."""
        if self._pool is not None:
            self._pool.terminate()
            self._pool = None

    async def ids(self, wanted: Iterable[Series]) -> list[int]:
        """Return each series' id, bringing its name up to date the first time."""
        db = await self._db()
        out = []
        for series in wanted:
            if series not in self._ids:
                self._ids[series] = await db.fetchval(
                    """
                    INSERT INTO series (source, device, quantity, name, spaces)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (source, device, quantity)
                    DO UPDATE SET name = excluded.name, spaces = excluded.spaces
                    RETURNING id
                    """,
                    *series,
                )
            out.append(self._ids[series])
        return out

    async def add_readings(self, known: Sequence[Series], batch: Batch) -> None:
        """Store a batch once, however often it is sent. `batch.series` index `known`."""
        used = sorted(set(batch.series))
        ids = dict(zip(used, await self.ids(known[index] for index in used), strict=True))
        db = await self._db()
        await db.execute(
            """
            INSERT INTO reading (series_id, at, value)
            SELECT series, to_timestamp(at), value
            FROM unnest($1::int[], $2::float8[], $3::float8[]) AS one (series, at, value)
            ON CONFLICT DO NOTHING
            """,
            [ids[index] for index in batch.series],
            batch.at,
            batch.value,
        )

    async def add_energy(self, source: str, device: str, rows: Sequence[Interval]) -> int:
        """Store intervals once each; return how many were new or had been revised."""
        quantities = sorted({row.quantity for row in rows})
        db = await self._db()
        found = await db.fetch(
            "SELECT quantity, id FROM series WHERE source = $1 AND device = $2", source, device
        )
        ids = {row["quantity"]: row["id"] for row in found}
        missing = [quantity for quantity in quantities if quantity not in ids]
        added = await self.ids(Series(source, device, quantity) for quantity in missing)
        ids.update(zip(missing, added, strict=True))
        changed = 0
        for first in range(0, len(rows), ROWS_AT_ONCE):
            part = rows[first : first + ROWS_AT_ONCE]
            done = await db.execute(
                """
                INSERT INTO energy (series_id, start, seconds, wh_in, wh_out)
                SELECT * FROM unnest($1::int[], $2::timestamptz[], $3::int[], $4::real[], $5::real[])
                ON CONFLICT (series_id, seconds, start) DO UPDATE
                SET wh_in = excluded.wh_in, wh_out = excluded.wh_out
                WHERE (energy.wh_in, energy.wh_out) IS DISTINCT FROM (excluded.wh_in, excluded.wh_out)
                """,
                [ids[row.quantity] for row in part],
                [row.start for row in part],
                [row.seconds for row in part],
                [row.wh_in for row in part],
                [row.wh_out for row in part],
            )
            changed += int(done.split()[-1])
        return changed

    async def latest_energy(self, source: str, device: str, seconds: int) -> datetime | None:
        """Where a device's energy record ends."""
        found: datetime | None = await (await self._db()).fetchval(
            """
            SELECT max(start) FROM energy
            WHERE seconds = $3
              AND series_id IN (SELECT id FROM series WHERE source = $1 AND device = $2)
            """,
            source,
            device,
            seconds,
        )
        return found
