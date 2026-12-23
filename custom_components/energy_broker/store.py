"""The energy database on the NAS."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

import asyncpg

from .buffer import Batch

# What a database that is away, restarting or refusing raises.
UNAVAILABLE = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)

ROWS_AT_ONCE = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source   text NOT NULL,       -- who measured it: 'span_local', 'span_cloud', 'opower', or 'house'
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

-- Energy over an interval. Minutes and hours describe the same time twice, and so do
-- sources: a total must always choose one `source` and one `seconds`. Source 'house'
-- holds the best hours: every circuit, and the calculated solar and house load.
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

# What SPAN calls the battery's breaker, and the panel it is in.
BATTERY_NAME = "Battery"
HOUSE = "MAIN 40"
LATE = timedelta(days=36)

# The main meter's hours, from its counters. An hour counts only when the panel was heard
# within ten minutes before both its ends: after a silence the counter makes up for the
# whole gap at once.
MAIN_METER = """
WITH meter AS (
    SELECT i.id AS into_id, o.id AS out_id
    FROM series i JOIN series o USING (source, device)
    WHERE source = 'span_local' AND device = $1
      AND i.quantity = 'lugs upstream meter/imported-energy'
      AND o.quantity = 'lugs upstream meter/exported-energy'
), ends AS (
    SELECT ending,
        (SELECT value FROM reading WHERE series_id = into_id
            AND at <= ending AND at > ending - interval '10 minutes'
            ORDER BY at DESC LIMIT 1) AS total_in,
        (SELECT value FROM reading WHERE series_id = out_id AND at <= ending
            ORDER BY at DESC LIMIT 1) AS total_out
    FROM meter, generate_series($2::timestamptz, now(), interval '1 hour') AS ending
), hours AS (
    SELECT lag(ending) OVER w AS start,
        total_in - lag(total_in) OVER w AS wh_in,
        total_out - lag(total_out) OVER w AS wh_out
    FROM ends WINDOW w AS (ORDER BY ending)
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT $3::int, start, 3600, wh_in, wh_out FROM hours WHERE wh_in >= 0 AND wh_out >= 0
"""

# Every circuit's hours. SPAN names a circuit's minute by its end, and its hour by its start.
# Its minutes can lack a few, and some of its hours leave out their first minutes, but
# neither ever counts too much: the larger is right.
CIRCUIT_SERIES = """
INSERT INTO series AS old (source, device, quantity, name, spaces)
SELECT 'house', device, 'circuit ' || array_to_string(spaces, '/'), name, spaces
FROM series WHERE source = 'span_cloud' AND spaces IS NOT NULL
ON CONFLICT (source, device, quantity) DO UPDATE SET name = excluded.name
WHERE old.name IS DISTINCT FROM excluded.name
"""
CIRCUITS = """
WITH pair AS (
    SELECT cloud.id AS cloud, house.id AS house
    FROM series cloud JOIN series house USING (device, spaces)
    WHERE cloud.source = 'span_cloud' AND house.source = 'house'
), metered AS (
    SELECT series_id, seconds, wh_in, wh_out,
        CASE seconds WHEN 60 THEN start - interval '1 minute' ELSE start END AS start
    FROM energy
    WHERE series_id IN (SELECT cloud FROM pair) AND seconds IN (60, 3600)
      AND start >= $1::timestamptz
), totals AS (
    SELECT series_id, seconds, time_bucket('1 hour', start) AS start,
        sum(wh_in) AS wh_in, sum(coalesce(wh_out, 0)) AS wh_out
    FROM metered
    WHERE start >= $1::timestamptz AND start < date_trunc('hour', now())
    GROUP BY 1, 2, 3
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT house, start, 3600, max(wh_in), max(wh_out)
FROM totals JOIN pair ON cloud = series_id
GROUP BY house, start
"""

# Solar is what the main meter counts beyond the grid; the house uses what the battery does
# not. The grid is SPAN's where it has it, otherwise the utility's.
CALCULATED = """
WITH flow AS (
    SELECT source, device, quantity, name, start, wh_in - coalesce(wh_out, 0) AS wh
    FROM energy JOIN series ON id = series_id
    WHERE seconds = 3600 AND start >= $1::timestamptz AND (
        (source = 'span_local' AND device = $2 AND quantity = 'main')
        OR (source = 'house' AND device = $2 AND name = $3)
        OR (source = 'opower' AND quantity = 'grid')
    )
    UNION ALL
    SELECT source, device, quantity, NULL, time_bucket('1 hour', start), coalesce(
        sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE seconds = 3600),
        sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE seconds = 60))
    FROM energy JOIN series ON id = series_id
    WHERE source = 'span_cloud' AND device = $2 AND quantity = 'grid'
      AND start >= $1::timestamptz
    GROUP BY 1, 2, 3, 5
), hours AS (
    SELECT start,
        max(wh) FILTER (WHERE source = 'span_local') AS main,
        max(wh) FILTER (WHERE source = 'house') AS battery,
        coalesce(max(wh) FILTER (WHERE source = 'span_cloud'),
                 max(wh) FILTER (WHERE source = 'opower')) AS grid
    FROM flow GROUP BY start
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT series_id, start, 3600, greatest(wh, 0), NULL
FROM hours, LATERAL (VALUES ($4::int, main - grid), ($5::int, main - battery)) AS one (series_id, wh)
WHERE wh IS NOT NULL
"""
REVISE = """
ON CONFLICT (series_id, seconds, start) DO UPDATE
SET wh_in = excluded.wh_in, wh_out = excluded.wh_out
WHERE (old.wh_in, old.wh_out) IS DISTINCT FROM (excluded.wh_in, excluded.wh_out)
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


class Hour(NamedTuple):
    """An hour's energy and the running totals at its end, in kWh, into and out."""

    start: datetime
    into: float
    back: float
    total_in: float
    total_out: float

    def used(self, back: bool) -> float:
        """Return the hour's energy in one direction."""
        return self.back if back else self.into

    def total(self, back: bool) -> float:
        """Return the running total in one direction."""
        return self.total_out if back else self.total_in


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

    async def refresh_hours(self) -> int:
        """Bring the best hours up to date; return how many were new or revised."""
        main, solar, load = await self.ids(
            (
                Series("span_local", HOUSE, "main"),
                Series("house", "house", "solar", "Solar"),
                Series("house", "house", "load", "House load"),
            )
        )
        db = await self._db()
        # From two days before the end of the last run; everything, the first time.
        since = await db.fetchval(
            """
            SELECT date_trunc('hour', coalesce(max(start) - interval '2 days', '2000-01-01'))
            FROM energy JOIN series ON id = series_id WHERE source = 'house' AND seconds = 3600
            """
        )
        # Readings begin with the broker; and the utility corrects a month back.
        recent = await db.fetchval("SELECT date_trunc('hour', now()) - interval '2 days'")
        await db.execute(CIRCUIT_SERIES)
        done = [
            await db.execute(MAIN_METER + REVISE, HOUSE, max(since, recent), main),
            await db.execute(CIRCUITS + REVISE, since),
            await db.execute(
                CALCULATED + REVISE, min(since, recent - LATE), HOUSE, BATTERY_NAME, solar, load
            ),
        ]
        return sum(int(one.split()[-1]) for one in done)

    async def hour_series(self) -> dict[int, Series]:
        """Return the series that have best hours, by id."""
        found = await (await self._db()).fetch(
            "SELECT * FROM series WHERE source = 'house' ORDER BY id"
        )
        return {
            row["id"]: Series(
                row["source"],
                row["device"],
                row["quantity"],
                row["name"],
                row["spaces"] and tuple(row["spaces"]),
            )
            for row in found
        }

    async def hours(self, since: datetime, series: int | None = None) -> dict[int, list[Hour]]:
        """Return the best hours since then with their running totals, by series."""
        found = await (await self._db()).fetch(
            """
            SELECT * FROM (
                SELECT series_id, start, wh_in::float8 / 1000 AS into,
                    coalesce(wh_out, 0)::float8 / 1000 AS back,
                    sum(wh_in::float8 / 1000) OVER w AS total_in,
                    sum(coalesce(wh_out, 0)::float8 / 1000) OVER w AS total_out
                FROM energy
                WHERE seconds = 3600 AND series_id IN (
                    SELECT id FROM series WHERE source = 'house' AND id = coalesce($2, id))
                WINDOW w AS (PARTITION BY series_id ORDER BY start)
            ) AS every WHERE start >= $1 ORDER BY series_id, start
            """,
            since,
            series,
        )
        out: dict[int, list[Hour]] = {}
        for number, *hour in found:
            out.setdefault(number, []).append(Hour(*hour))
        return out
