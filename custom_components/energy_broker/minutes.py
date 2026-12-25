"""What stays of the second-by-second readings: each minute condensed, and the fixed facts.

A new kind of number is condensed until it is named here.
"""

from __future__ import annotations

# Facts about the house that hardly ever change. The first value and every change are kept.
FACTS = (
    "breaker/poles",
    "breaker/rating",
    "connection/count",
    "connection/service-rating",
    "info/data-model-version",
    "info/hardware-version",
    "info/nameplate-capacity",
    "info/nominal-voltage",
    "info/spaces",
    "pcs/feed-import-limit",
    "pcs/import-limit",
    "pcs/off-grid-import-limit",
    "pcs/priority",
    "pcs/requested-import-limit",
    "shed-forecast/full-charge-time-to-priority-shed",
    "shed-forecast/full-charge-total-time-remaining",
    "shed-forecast/time-to-priority-shed",
    "shed-forecast/total-time-remaining",
)
# Where the house is: never recorded.
PRIVATE = ("info/latitude", "info/longitude", "status/postal-code")
# Not kept at all: where the house is, which 0.5.0 still recorded, and the battery's power a
# second time, as `bess meter/active-power` with the opposite sign.
DROPPED = (*PRIVATE, "power-flows/battery")

# How long each source may say nothing before it counts as silent. A panel's main power changes
# every second or two. Tesla is asked every 30 s and reports then, changed or not: this allows
# two missed reports, and some delay.
QUIET = {"span_local": 60, "tesla": 120}
_QUIET = ", ".join(f"('{source}', interval '{seconds} s')" for source, seconds in QUIET.items())

_SOURCES = ", ".join(f"'{source}'" for source in QUIET)

SCHEMA = """
-- Every minute of every reading, for good. The mean is weighted by how long each value held.
-- `seconds` is how much of the minute is known, so energy is mean * seconds, never mean * 60.
-- No row means that the device was not heard.
CREATE TABLE IF NOT EXISTS reading_minute (
    minute    timestamptz      NOT NULL,
    series_id integer          NOT NULL REFERENCES series,
    seconds   real             NOT NULL,
    mean      double precision NOT NULL,
    min       double precision NOT NULL,
    max       double precision NOT NULL,
    PRIMARY KEY (series_id, minute)
) WITH (
    tsdb.hypertable,
    tsdb.partition_column = 'minute',
    tsdb.chunk_interval = '7 days',
    tsdb.segmentby = 'series_id',
    tsdb.orderby = 'minute'
);

-- Breaker ratings and the like: the first value, and each change.
CREATE TABLE IF NOT EXISTS fact (
    at        timestamptz      NOT NULL,
    series_id integer          NOT NULL REFERENCES series,
    value     double precision NOT NULL,
    PRIMARY KEY (series_id, at)
);
"""

# The condensed minutes from $1 to $2, both whole minutes, without the kinds in $3.
#
# Only changes are recorded, so a value holds until the next one; but not while its device is
# silent (`QUIET`), or Home Assistant is off: then nothing is known from the last word to the
# next. A value from before $1 whose reading is already deleted is taken from its last minute,
# if it was the same all through it.
CONDENSED = f"""
WITH heard_from (source, quiet) AS (VALUES {_QUIET}), local AS (
    SELECT id, device, quiet, split_part(quantity, ' ', -1) <> ALL($3::text[]) AS wanted
    FROM series JOIN heard_from USING (source)
), before AS (
    SELECT id, device, quiet, wanted, last.at, last.value
    FROM local, LATERAL (SELECT at, value FROM reading WHERE series_id = id AND at < $1
                         ORDER BY at DESC LIMIT 1) AS last
), known AS (
    SELECT id, device, quiet, wanted, at, value, true AS heard
    FROM local JOIN reading ON series_id = id WHERE at >= $1 AND at < $2
    UNION ALL
    SELECT id, device, quiet, wanted, $1::timestamptz, value, false FROM before
    UNION ALL
    SELECT id, device, quiet, wanted, $1::timestamptz, last.mean, false
    FROM local, LATERAL (SELECT min, max, mean FROM reading_minute
                         WHERE series_id = id AND minute < $1 ORDER BY minute DESC LIMIT 1) AS last
    WHERE wanted AND last.min = last.max AND id NOT IN (SELECT id FROM before)
), beat AS (
    SELECT device, quiet, at FROM known WHERE heard
    UNION SELECT device, quiet, max(at) FROM before GROUP BY device, quiet
), gap AS (
    SELECT device, quiet, at,
        (at - lag(at) OVER (PARTITION BY device ORDER BY at) > quiet) IS TRUE AS new
    FROM beat
), numbered AS (
    SELECT device, quiet, at,
        count(*) FILTER (WHERE new) OVER (PARTITION BY device ORDER BY at) AS number
    FROM gap
), awake AS (
    SELECT device, min(at) AS began,
        CASE WHEN $2 - max(at) <= quiet THEN $2 ELSE max(at) END AS ended
    FROM numbered GROUP BY device, quiet, number
), span AS (
    SELECT id, device, at, value, heard,
        coalesce(lead(at) OVER (PARTITION BY id ORDER BY at, heard), $2) AS until
    FROM known WHERE wanted
), part AS (
    SELECT id, minute, span.at, value, heard,
        greatest(span.at, began, minute) AS first,
        least(until, ended, minute + interval '1 minute') AS last
    FROM span JOIN awake ON awake.device = span.device AND began <= until AND ended >= span.at,
        generate_series(date_trunc('minute', greatest(span.at, began)), least(until, ended),
                        interval '1 minute') AS minute
), held AS (
    SELECT id, minute, at, value, extract(epoch FROM last - first)::float8 AS s
    FROM part
    -- A value that a silence cuts off at once was still seen.
    WHERE minute < $2 AND (last > first OR (heard AND last = first AND first = at))
)
SELECT id AS series_id, minute, sum(s ORDER BY at, s)::real AS seconds,
    coalesce(sum(value * s ORDER BY at, s) / nullif(sum(s ORDER BY at, s), 0), avg(value)) AS mean,
    min(value) AS min, max(value) AS max
FROM held GROUP BY id, minute
"""
CONDENSE = (
    "INSERT INTO reading_minute AS old (series_id, minute, seconds, mean, min, max)"
    + CONDENSED
    + """
ON CONFLICT (series_id, minute) DO UPDATE
SET seconds = excluded.seconds, mean = excluded.mean, min = excluded.min, max = excluded.max
WHERE (old.seconds, old.mean, old.min, old.max)
    IS DISTINCT FROM (excluded.seconds, excluded.mean, excluded.min, excluded.max)
"""
)

# The facts in $3 that are new or changed from $1 to $2.
CHANGED_FACTS = """
SELECT at, series_id, value FROM (
    SELECT at, series_id, value, coalesce(
        lag(value) OVER (PARTITION BY series_id ORDER BY at),
        (SELECT value FROM fact WHERE fact.series_id = reading.series_id AND fact.at < reading.at
         ORDER BY fact.at DESC LIMIT 1)) AS before
    FROM reading JOIN series ON id = series_id
    WHERE source = 'span_local' AND split_part(quantity, ' ', -1) = ANY($3::text[])
      AND at >= $1 AND at < $2
) AS found WHERE before IS DISTINCT FROM value
"""
KEEP_FACTS = "INSERT INTO fact (at, series_id, value)" + CHANGED_FACTS + "ON CONFLICT DO NOTHING"

# Minutes before $1 that have readings and are not condensed: how many, and the first and last.
MISSING = f"""
SELECT count(*) AS minutes, min(minute) AS first, max(minute) AS last FROM (
    SELECT DISTINCT series_id, date_trunc('minute', at) AS minute
    FROM reading JOIN series ON id = series_id
    WHERE source IN ({_SOURCES}) AND split_part(quantity, ' ', -1) <> ALL($2::text[]) AND at < $1
) AS due
WHERE NOT EXISTS (
    SELECT FROM reading_minute done
    WHERE done.series_id = due.series_id AND done.minute = due.minute)
"""
