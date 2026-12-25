"""The energy database on the NAS."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import asyncpg

from . import minutes
from .buffer import Batch
from .events import DETAILED, Event
from .mix import Flow, used_prices
from .rates import Plan, Rate

BEGINNING = datetime(2000, 1, 1, tzinfo=UTC)
# What a database that is away, restarting or refusing raises.
UNAVAILABLE = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)

ROWS_AT_ONCE = 5000
# How much is condensed at once: about 750,000 readings.
CONDENSED_AT_ONCE = timedelta(hours=6)
# Each run goes this far back, for readings that came late.
CONDENSED_AGAIN = timedelta(hours=2)
_LOGGER = logging.getLogger(__name__)
# Home Assistant calls the gas figure CCF. PG&E's meter counts whole CCF, and what arrives
# is that count times a factor near 1.07 that changes from month to month: therms.
WH_PER_THERM = 29_307.1

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source   text NOT NULL,       -- who measured it: 'span_local', 'span_cloud', 'tesla', 'opower', or 'house'
    device   text NOT NULL,       -- 'MAIN 40', 'MAIN 16', 'Powerwall', 'SMUD', 'PG&E'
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

-- Outages, grid services, overloads and silent panels.
CREATE TABLE IF NOT EXISTS event (
    at     timestamptz NOT NULL,
    ended  timestamptz,            -- null while it lasts
    kind   text        NOT NULL,   -- 'outage', 'grid_service', 'battery_held', 'overload', 'panel_silent'
    device text        NOT NULL,   -- 'House', 'Powerwall', the panel or the circuit
    detail text,
    PRIMARY KEY (kind, device, at)
);

-- The readings around outages and overloads. These stay when `reading` is cleared.
CREATE TABLE IF NOT EXISTS event_reading (
    at        timestamptz      NOT NULL,
    series_id integer          NOT NULL REFERENCES series,
    value     double precision NOT NULL,
    PRIMARY KEY (series_id, at)
) WITH (
    tsdb.hypertable,
    tsdb.partition_column = 'at',
    tsdb.chunk_interval = '1 month',
    tsdb.segmentby = 'series_id',
    tsdb.orderby = 'at'
);

-- What something is set to: one row for each change, words included.
CREATE TABLE IF NOT EXISTS setting (
    at     timestamptz NOT NULL,
    source text        NOT NULL,   -- 'tesla'
    name   text        NOT NULL,   -- 'operation_mode', 'backup_reserve'
    value  text        NOT NULL,
    PRIMARY KEY (source, name, at)
);

-- Which rate plan held from which day on: one row for each change.
CREATE TABLE IF NOT EXISTS rate_plan (
    utility   text NOT NULL,       -- 'SMUD'
    since     date NOT NULL,
    plan      text NOT NULL,       -- 'time_of_day', 'critical_peak', 'low_use'
    confirmed text NOT NULL,       -- by the 'utility', a 'bill', or only 'assumed'
    PRIMARY KEY (utility, since)
);

-- What a utility itself says a day cost, in dollars, where its prices are not known here.
CREATE TABLE IF NOT EXISTS utility_cost (
    start     timestamptz NOT NULL,
    series_id integer     NOT NULL REFERENCES series,
    cost      real        NOT NULL,
    PRIMARY KEY (series_id, start)
);

-- What the grid charges and pays, in dollars per kWh, on the plan that held. Costs are never
-- stored: they are these times the energy.
CREATE TABLE IF NOT EXISTS price (
    start  timestamptz PRIMARY KEY,
    period text NOT NULL,          -- 'off_peak', 'mid_peak', 'peak'
    buy    real NOT NULL,
    sell   real NOT NULL
);
-- What a kWh used in the house cost: grid, solar and battery together. Null where not known yet.
ALTER TABLE price ADD COLUMN IF NOT EXISTS used real;

-- The best hours with their prices; not the grid's days from before it had hours. For a circuit, `cost` is what its use would cost from
-- the grid and `paid` what it did cost, with solar and battery; for the grid itself, `cost` is the charge and `credit` what is paid for exports.
CREATE OR REPLACE VIEW hourly AS
SELECT start, device, quantity, name, period,
    wh_in / 1000 AS kwh_in, wh_out / 1000 AS kwh_out,
    wh_in / 1000 * buy AS cost, wh_out / 1000 * sell AS credit,
    wh_in / 1000 * coalesce(used, buy) AS paid
FROM energy JOIN series ON id = series_id JOIN price USING (start)
WHERE source = 'house' AND seconds = 3600;

-- Up to 0.6 a panel's own name was kept, which is where the house is.
UPDATE series SET name = NULL
WHERE source = 'span_local' AND quantity LIKE 'panel %' AND name IS NOT NULL;
"""

# What SPAN calls the battery's breaker, and the panel it is in.
BATTERY_NAME = "Battery"
HOUSE = "MAIN 40"
LATE = timedelta(days=36)
WARM_UP = timedelta(days=7)
GRID = ("house", "house", "grid", "Grid")
# The cost of the grid's energy is worked out from its hours, not stored: it has no id.
COST_ID = 0
# The other panel is fed by the main one, whose own electronics use this much (measured).
FED = "MAIN 16"
OWN_WH = 11.3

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

# The battery's hours as Tesla counts them, from its lifetime counters, with the same care. They
# stand beside SPAN's, which count at the breaker, and are in no total of the house.
TESLA_HOURS = """
WITH counter AS (
    SELECT max(id) FILTER (WHERE quantity = 'battery_energy_charged') AS into_id,
        max(id) FILTER (WHERE quantity = 'battery_energy_discharged') AS out_id,
        max(id) FILTER (WHERE quantity = 'battery_power') AS power_id
    FROM series WHERE source = 'tesla'
), ends AS (
    SELECT ending,
        EXISTS (SELECT FROM reading WHERE series_id = power_id
            AND at <= ending AND at > ending - interval '10 minutes') AS heard,
        (SELECT value FROM reading WHERE series_id = into_id AND at <= ending
            ORDER BY at DESC LIMIT 1) AS total_in,
        (SELECT value FROM reading WHERE series_id = out_id AND at <= ending
            ORDER BY at DESC LIMIT 1) AS total_out
    FROM counter, generate_series($1::timestamptz, now(), interval '1 hour') AS ending
), hours AS (
    SELECT lag(ending) OVER w AS start, heard AND lag(heard) OVER w AS heard,
        (total_in - lag(total_in) OVER w) * 1000 AS wh_in,
        (total_out - lag(total_out) OVER w) * 1000 AS wh_out
    FROM ends WINDOW w AS (ORDER BY ending)
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT $2::int, start, 3600, wh_in, wh_out FROM hours
WHERE heard AND wh_in >= 0 AND wh_out >= 0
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

# The main meter where its readings are missing: what its circuits, the other panel and its
# own electronics used. Within 29 Wh in 95% of the hours that have both.
REBUILT = """
WITH fed AS (
    SELECT time_bucket('1 hour', start) AS start, coalesce(
        sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE seconds = 3600),
        sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE seconds = 60)) AS wh
    FROM energy JOIN series ON id = series_id
    WHERE source = 'span_cloud' AND device = $3 AND quantity = 'grid'
      AND start >= $1::timestamptz AND start < date_trunc('hour', now())
    GROUP BY 1
), circuits AS (
    SELECT start, sum(wh_in - coalesce(wh_out, 0)) AS wh
    FROM energy JOIN series ON id = series_id
    WHERE source = 'house' AND device = $2 AND spaces IS NOT NULL AND seconds = 3600
      AND start >= $1::timestamptz
    GROUP BY 1
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT $5::int, start, 3600, circuits.wh + fed.wh + $4::float8, NULL
FROM circuits JOIN fed USING (start)
WHERE NOT EXISTS (
    SELECT FROM energy known JOIN series ON id = known.series_id
    WHERE source = 'span_local' AND device = $2 AND quantity = 'main'
      AND known.seconds = 3600 AND known.start = circuits.start)
"""

# The grid is SMUD's meter, which the bill is made from; SPAN fills the days SMUD has not
# sent yet.
GRID_HOURS = """
WITH sent AS (
    SELECT start, wh_in, wh_out FROM energy JOIN series ON id = series_id
    WHERE source = 'opower' AND quantity = 'grid' AND seconds = 3600
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT $3::int, start, 3600, wh_in, wh_out FROM sent WHERE start >= $1::timestamptz
UNION ALL
SELECT $3::int, time_bucket('1 hour', start) AS hour, 3600, sum(wh_in), sum(coalesce(wh_out, 0))
FROM energy JOIN series ON id = series_id
WHERE source = 'span_cloud' AND device = $2 AND quantity = 'grid' AND seconds = 60
  AND start >= (SELECT max(start) + interval '1 hour' FROM sent)
  AND start < date_trunc('hour', now())
GROUP BY hour
"""

# Before its first hours, SMUD gives days. A day without export is spread over its hours as
# the house used them, where all of those are known: the two agree within 2% on most days.
SPREAD_DAYS = """
WITH day AS (
    SELECT start, wh_in FROM energy JOIN series ON id = series_id
    WHERE source = 'opower' AND quantity = 'grid' AND seconds = 86400 AND wh_out = 0
      AND start < (SELECT min(start) FROM energy JOIN series ON id = series_id
                   WHERE source = 'opower' AND quantity = 'grid' AND seconds = 3600)
), used AS (
    SELECT day.start AS day, day.wh_in, load.start, load.wh_in AS wh,
        count(*) OVER w AS hours, sum(load.wh_in) OVER w AS total
    FROM day JOIN energy load ON load.start >= day.start
        AND load.start < day.start + interval '24 hours'
    WHERE load.series_id = $1 AND load.seconds = 3600
    WINDOW w AS (PARTITION BY day.start)
)
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT one.series, start, 3600, wh_in * wh / total, 0
FROM used, LATERAL (VALUES ($2::int), ($3::int)) AS one (series)
WHERE hours = 24 AND total > 0
"""
# The other days stay whole, and so have no price.
WHOLE_DAYS = """
INSERT INTO energy AS old (series_id, start, seconds, wh_in, wh_out)
SELECT $1::int, day.start, 86400, day.wh_in, day.wh_out
FROM energy day JOIN series ON id = day.series_id
WHERE source = 'opower' AND quantity = 'grid' AND day.seconds = 86400
  AND NOT EXISTS (
    SELECT FROM energy hour WHERE hour.series_id = $1 AND hour.seconds = 3600
      AND hour.start >= day.start AND hour.start < day.start + interval '24 hours')
"""

# How far SPAN's grid is from SMUD's over the last week SMUD has sent, in percent.
DIFFERENCE = """
WITH hours AS (
    SELECT time_bucket('1 hour', start) AS start,
        sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE source = 'opower') AS smud,
        sum(wh_in + coalesce(wh_out, 0)) FILTER (WHERE source = 'opower') AS flow,
        coalesce(
            sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE source = 'span_cloud' AND seconds = 60),
            sum(wh_in - coalesce(wh_out, 0)) FILTER (WHERE source = 'span_cloud')) AS span
    FROM energy JOIN series ON id = series_id
    WHERE quantity = 'grid' AND seconds IN (60, 3600)
      AND (source = 'opower' OR (source = 'span_cloud' AND device = $1))
      AND start > now() - interval '14 days'
    GROUP BY 1
), week AS (
    SELECT * FROM hours WHERE smud IS NOT NULL AND span IS NOT NULL
    ORDER BY start DESC LIMIT 168
)
SELECT (100 * sum(span - smud) / nullif(sum(flow), 0))::float8 FROM week HAVING count(*) = 168
"""

# Keeps the readings that are about to go, around the beginning and the end of what needs them.
KEEP = """
INSERT INTO event_reading (at, series_id, value)
SELECT reading.at, series_id, value
FROM event CROSS JOIN LATERAL (VALUES (event.at), (ended)) AS edge (moment)
JOIN reading ON reading.at BETWEEN moment - $1::interval AND moment + $1::interval
WHERE kind = ANY($2::text[]) AND reading.at < $3
  AND event.at > (SELECT min(at) FROM reading) - interval '30 days'
ON CONFLICT DO NOTHING
"""

# Solar is what the main meter counts beyond the grid; the house uses what the battery does
# not. The grid is SPAN's where it has it, otherwise the utility's.
CALCULATED = """
WITH flow AS (
    SELECT source, device, quantity, name, start, wh_in - coalesce(wh_out, 0) AS wh
    FROM energy JOIN series ON id = series_id
    WHERE seconds = 3600 AND start >= $1::timestamptz AND (
        (source IN ('span_local', 'calculated') AND device = $2 AND quantity = 'main')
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
        coalesce(max(wh) FILTER (WHERE source = 'span_local'),
                 max(wh) FILTER (WHERE source = 'calculated')) AS main,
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
# The house's money. What the house used at the grid's prices, less what the solar and the
# battery saved, is what the grid cost: solar sent out saves only what it is paid. Hours
# where the house is not known count for the grid alone.
HOUSE_COSTS = """
WITH hour AS (
    SELECT start, seconds,
        max(wh_in) FILTER (WHERE quantity = 'load') / 1000 AS load,
        max(wh_in) FILTER (WHERE quantity = 'solar') / 1000 AS solar,
        max(wh_in) FILTER (WHERE quantity = 'grid') / 1000 AS bought,
        max(wh_out) FILTER (WHERE quantity = 'grid') / 1000 AS sold,
        max(wh_in) FILTER (WHERE name = $3) / 1000 AS charged,
        max(wh_out) FILTER (WHERE name = $3) / 1000 AS discharged
    FROM energy JOIN series ON id = series_id
    WHERE source = 'house' AND seconds IN (3600, 86400) AND start >= $1 AND start < $2
    GROUP BY start, seconds
)
SELECT sum(load) AS load, sum(load * buy) AS load_cost,
    sum(solar) AS solar, sum(solar * buy - coalesce(sold, 0) * (buy - sell)) AS solar_saved,
    sum(charged) AS charged, sum(discharged) AS discharged,
    sum((discharged - charged) * buy) AS battery_saved,
    sum(bought) AS bought, sum(bought * buy) AS bought_cost,
    sum(sold) AS sold, sum(sold * sell) AS sold_credit,
    count(*) FILTER (WHERE seconds = 3600 AND bought IS NOT NULL AND load IS NULL) AS unknown_hours,
    count(*) FILTER (WHERE seconds = 86400) AS unpriced_days
FROM hour LEFT JOIN price ON price.start = hour.start AND seconds = 3600
"""
GAS = """
SELECT sum(wh_in::float8) / $3 AS therms, sum(cost::float8) AS cost,
    extract(epoch FROM max(start))::float8 * 1000 AS until
FROM energy JOIN series ON id = series_id LEFT JOIN utility_cost USING (series_id, start)
WHERE source = 'opower' AND quantity = 'gas' AND start >= $1 AND start < $2
"""
FLOWS = """
SELECT start, buy,
    max(wh_in) FILTER (WHERE quantity = 'grid') / 1000 AS bought,
    max(wh_out) FILTER (WHERE quantity = 'grid') / 1000 AS sold,
    max(wh_in) FILTER (WHERE quantity = 'solar') / 1000 AS solar,
    max(wh_in) FILTER (WHERE name = $2) / 1000 AS charged,
    max(wh_out) FILTER (WHERE name = $2) / 1000 AS discharged
FROM energy JOIN series ON id = series_id JOIN price USING (start)
WHERE source = 'house' AND seconds = 3600 AND start >= $1
  AND (quantity IN ('grid', 'solar') OR name = $2)
GROUP BY start, buy
ORDER BY start
"""
# Each circuit by rate period: what it cost, and what it would have cost from the grid alone.
CIRCUIT_COSTS = """
SELECT device, quantity, name, spaces, period, sum(wh_in::float8) / 1000 AS kwh,
    sum(wh_in::float8 * coalesce(used, buy)) / 1000 AS cost,
    sum(wh_in::float8 * buy) / 1000 AS from_grid
FROM energy JOIN series ON id = series_id JOIN price USING (start)
WHERE source = 'house' AND seconds = 3600 AND spaces IS NOT NULL
  AND start >= $1 AND start < $2
GROUP BY id, period
ORDER BY id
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
    """An hour's energy and the running totals at its end, into and out, in kWh or dollars.

    A whole day's, where only that is known.
    """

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
                await pool.execute(SCHEMA + minutes.SCHEMA)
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

    async def condense(self, until: datetime, oldest: datetime | None = None) -> int:
        """Condense the readings up to a time; return how many minutes were new or revised.

        It begins where the last run ended, or at the `oldest` reading written since.
        """
        db = await self._db()
        first, done = await db.fetchrow(
            "SELECT (SELECT min(at) FROM reading), (SELECT max(minute) FROM reading_minute)"
        )
        if first is None:
            return 0
        since = min(one for one in (oldest, done or first, until - CONDENSED_AGAIN) if one)
        if done and since <= first <= done:
            # What held before the oldest reading is deleted, so its minute is known better already.
            first += timedelta(minutes=1)
        return await self._condense(max(since, first), until)

    async def _condense(self, since: datetime, until: datetime) -> int:
        db = await self._db()
        start = since.replace(second=0, microsecond=0)
        until = until.replace(second=0, microsecond=0)
        changed = 0
        while start < until:
            end = min(start + CONDENSED_AT_ONCE, until)
            async with db.acquire() as one, one.transaction():
                done = await one.execute(
                    minutes.CONDENSE, start, end, [*minutes.FACTS, *minutes.DROPPED]
                )
                await one.execute(minutes.KEEP_FACTS, start, end, list(minutes.FACTS))
            changed += int(done.split()[-1])
            start = end
        return changed

    async def _missing(self, before: datetime) -> int:
        """Return how many minutes before then are not condensed, after trying once more."""
        db = await self._db()
        kinds = [*minutes.FACTS, *minutes.DROPPED]
        found = await db.fetchrow(minutes.MISSING, before, kinds)
        if found["minutes"]:
            try:
                # Well past the last one, to see whether a silence began there.
                await self._condense(found["first"], found["last"] + CONDENSED_AGAIN)
            except UNAVAILABLE as err:
                _LOGGER.warning("The oldest readings could not be condensed: %s", err)
            found = await db.fetchrow(minutes.MISSING, before, kinds)
        return int(found["minutes"])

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
        main, tesla, rebuilt, solar, load, grid, spread = await self.ids(
            (
                Series("span_local", HOUSE, "main"),
                Series("tesla", "Powerwall", "battery"),
                Series("calculated", HOUSE, "main", "Main meter, rebuilt from the circuits"),
                Series("house", "house", "solar", "Solar"),
                Series("house", "house", "load", "House load"),
                Series(*GRID),
                Series("calculated", "SMUD", "grid", "SMUD's days, spread as the house used them"),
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
            await db.execute(TESLA_HOURS + REVISE, max(since, recent), tesla),
            await db.execute(CIRCUITS + REVISE, since),
            await db.execute(
                REBUILT + REVISE, min(since, recent - LATE), HOUSE, FED, OWN_WH, rebuilt
            ),
            await db.execute(
                CALCULATED + REVISE, min(since, recent - LATE), HOUSE, BATTERY_NAME, solar, load
            ),
            await db.execute(
                GRID_HOURS + REVISE,
                min(since, recent - LATE) if await self._has_hours(grid) else BEGINNING,
                HOUSE,
                grid,
            ),
        ]
        # The days before SMUD's hours do not change any more.
        if not await self._has_hours(spread):
            done.append(await db.execute(SPREAD_DAYS + REVISE, load, spread, grid))
            done.append(await db.execute(WHOLE_DAYS + REVISE, grid))
        return sum(int(one.split()[-1]) for one in done)

    async def _has_hours(self, series: int) -> bool:
        found: bool = await (await self._db()).fetchval(
            "SELECT EXISTS (SELECT FROM energy WHERE series_id = $1 AND seconds = 3600)", series
        )
        return found

    async def difference(self) -> float | None:
        """Return how far SPAN's grid is from SMUD's, in percent, over a week."""
        found: float | None = await (await self._db()).fetchval(DIFFERENCE, HOUSE)
        return found

    async def add_costs(
        self, source: str, device: str, quantity: str, costs: Sequence[tuple[datetime, float]]
    ) -> int:
        """Store what the utility says its days cost; return how many were new or revised."""
        db = await self._db()
        done = await db.execute(
            """
            INSERT INTO utility_cost AS old (series_id, start, cost)
            SELECT id, day.start, day.cost
            FROM series, unnest($4::timestamptz[], $5::real[]) AS day (start, cost)
            WHERE source = $1 AND device = $2 AND quantity = $3
            ON CONFLICT (series_id, start) DO UPDATE SET cost = excluded.cost
            WHERE old.cost IS DISTINCT FROM excluded.cost
            """,
            source,
            device,
            quantity,
            [start for start, _ in costs],
            [cost for _, cost in costs],
        )
        return int(done.split()[-1])

    async def plans(self, utility: str, assumed: str) -> tuple[Plan, ...]:
        """Return a utility's plans from the oldest to the newest; the first is assumed."""
        db = await self._db()
        await db.execute(
            """
            INSERT INTO rate_plan SELECT $1::text, $2::date, $3::text, 'assumed'
            WHERE NOT EXISTS (SELECT FROM rate_plan WHERE utility = $1)
            """,
            utility,
            BEGINNING.date(),
            assumed,
        )
        rows = await db.fetch(
            "SELECT since, plan, confirmed FROM rate_plan WHERE utility = $1 ORDER BY since",
            utility,
        )
        return tuple(Plan(*row) for row in rows)

    async def add_plan(self, utility: str, plan: Plan) -> None:
        """Record the plan that holds from a day on."""
        await (await self._db()).execute(
            """
            INSERT INTO rate_plan (utility, since, plan, confirmed) VALUES ($1, $2, $3, $4)
            ON CONFLICT (utility, since)
            DO UPDATE SET plan = excluded.plan, confirmed = excluded.confirmed
            """,
            utility,
            *plan,
        )

    async def set_prices(self, price: Callable[[datetime], Rate], since: datetime | None) -> int:
        """Price every hour since then, or of the whole record; return how many changed."""
        db = await self._db()
        starts = await db.fetch(
            """
            SELECT generate_series(
                coalesce($1, (SELECT min(start) FROM energy WHERE seconds = 3600)),
                now(), interval '1 hour') AS start
            """,
            since,
        )
        rates = [(row["start"], price(row["start"])) for row in starts]
        done = await db.execute(
            """
            INSERT INTO price AS old (start, period, buy, sell)
            SELECT * FROM unnest($1::timestamptz[], $2::text[], $3::real[], $4::real[])
            ON CONFLICT (start) DO UPDATE
            SET period = excluded.period, buy = excluded.buy, sell = excluded.sell
            WHERE (old.period, old.buy, old.sell)
                IS DISTINCT FROM (excluded.period, excluded.buy, excluded.sell)
            """,
            [start for start, _ in rates],
            [rate.period.value for _, rate in rates],
            [rate.buy for _, rate in rates],
            [rate.sell for _, rate in rates],
        )
        return int(done.split()[-1])

    async def set_used_prices(self, since: datetime | None) -> int:
        """Work out what the used energy cost since then, or always; return how many changed."""
        db = await self._db()
        # The battery's content turns over in a day or two, so a week before is enough to know it.
        begin = since - WARM_UP if since else BEGINNING
        found = [
            (start, price)
            for start, price in used_prices(
                Flow(*row) for row in await db.fetch(FLOWS, begin, BATTERY_NAME)
            )
            if since is None or start >= since
        ]
        done = await db.execute(
            """
            UPDATE price SET used = hour.used
            FROM unnest($1::timestamptz[], $2::real[]) AS hour (start, used)
            WHERE price.start = hour.start AND price.used IS DISTINCT FROM hour.used
            """,
            [start for start, _ in found],
            [price for _, price in found],
        )
        return int(done.split()[-1])

    async def add_event(self, event: Event) -> None:
        """Store what began or ended. One that already lasts does not begin again."""
        db = await self._db()
        if event.active is False:
            await db.execute(
                """
                UPDATE event SET ended = greatest($3::timestamptz, at)
                WHERE kind = $1 AND device = $2 AND ended IS NULL
                """,
                event.kind,
                event.device,
                event.at,
            )
            return
        await db.execute(
            """
            INSERT INTO event (at, ended, kind, device, detail)
            SELECT $1::timestamptz, $2::timestamptz, $3::text, $4::text, $5::text
            WHERE NOT EXISTS (
                SELECT FROM event WHERE kind = $3 AND device = $4 AND ended IS NULL)
            ON CONFLICT DO NOTHING
            """,
            event.at,
            None if event.active else event.at,
            event.kind,
            event.device,
            event.detail,
        )

    async def add_setting(self, at: datetime, source: str, name: str, value: str) -> None:
        """Store what something was set to, if that is new."""
        await (await self._db()).execute(
            """
            INSERT INTO setting (at, source, name, value)
            SELECT $1::timestamptz, $2::text, $3::text, $4::text
            WHERE $4 IS DISTINCT FROM (
                SELECT value FROM setting WHERE source = $2 AND name = $3 ORDER BY at DESC LIMIT 1)
            ON CONFLICT DO NOTHING
            """,
            at,
            source,
            name,
            value,
        )

    async def tidy(self, readings: timedelta, around: timedelta, metered: timedelta | None) -> int:
        """Delete what is older than chosen, but first keep the readings around events.

        Readings go by the full day, and only once they are condensed: returns how many minutes
        are missing. SPAN's own minutes stay for ever where `metered` is None.
        """
        db = await self._db()
        before = (datetime.now(UTC) - readings).replace(hour=0, minute=0, second=0, microsecond=0)
        missing = await self._missing(before)
        async with db.acquire() as one, one.transaction():
            await one.execute(KEEP, around, list(DETAILED), before)
            if not missing:
                await one.execute(
                    "SELECT drop_chunks('reading', older_than => $1::timestamptz)", before
                )
            if metered is not None:
                await one.execute(
                    "DELETE FROM energy WHERE seconds = 60 AND start < now() - $1::interval",
                    metered,
                )
        return missing

    async def costs(
        self, start: datetime, end: datetime
    ) -> tuple[
        dict[str, float | None],
        dict[str, float | None],
        list[tuple[Series, str, float, float, float]],
    ]:
        """Return the house's energy and money between two times, the gas, and the circuits'."""
        db = await self._db()
        house = await db.fetchrow(HOUSE_COSTS, start, end, BATTERY_NAME)
        gas = await db.fetchrow(GAS, start, end, WH_PER_THERM)
        rows = await db.fetch(CIRCUIT_COSTS, start, end)
        return (
            dict(house),
            dict(gas),
            [
                (
                    Series("house", device, quantity, name, tuple(spaces)),
                    period,
                    kwh,
                    cost,
                    extra,
                )
                for device, quantity, name, spaces, period, kwh, cost, extra in rows
            ],
        )

    async def hour_series(self) -> dict[int, Series]:
        """Return the series that have best hours, by id, and the grid's cost."""
        found = await (await self._db()).fetch(
            "SELECT * FROM series WHERE source = 'house' ORDER BY id"
        )
        return {COST_ID: Series("house", "house", "cost", "Grid cost")} | {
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
            WITH hour AS (
                SELECT series_id, start, wh_in::float8 / 1000 AS into,
                    coalesce(wh_out, 0)::float8 / 1000 AS back
                FROM energy
                WHERE seconds IN (3600, 86400) AND series_id IN (
                    SELECT id FROM series WHERE source = 'house' AND id = coalesce($2, id))
                UNION ALL
                SELECT $3::int, start, wh_in::float8 / 1000 * buy,
                    coalesce(wh_out, 0)::float8 / 1000 * sell
                FROM energy JOIN series ON id = series_id JOIN price USING (start)
                WHERE seconds = 3600 AND source = 'house' AND quantity = 'grid'
                  AND $3 = coalesce($2, $3)
            )
            SELECT * FROM (
                SELECT *, sum("into") OVER w AS total_in, sum(back) OVER w AS total_out
                FROM hour WINDOW w AS (PARTITION BY series_id ORDER BY start)
            ) AS every WHERE start >= $1 ORDER BY series_id, start
            """,
            since,
            series,
            COST_ID,
        )
        out: dict[int, list[Hour]] = {}
        for number, *hour in found:
            out.setdefault(number, []).append(Hour(*hour))
        return out
