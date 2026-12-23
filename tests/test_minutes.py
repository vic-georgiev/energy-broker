"""Condensing the readings, on a real TimescaleDB.

Runs only where ENERGY_TRIAL names an empty database, such as `energy_trial`. The address and
the user come from PGHOST and PGUSER, the password from ~/.pgpass. The tables are emptied.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from unittest.mock import patch

import asyncpg
import pytest
from pytest_socket import socket_allow_hosts

from custom_components.energy_broker import store
from custom_components.energy_broker.buffer import Batch
from custom_components.energy_broker.store import Series, Store

TRIAL = os.environ.get("ENERGY_TRIAL", "")
START = datetime(2026, 12, 1, 10, tzinfo=UTC)
POWER = "circuit 1 meter/active-power"
OTHER = "circuit 2 meter/active-power"
RATING = "circuit 1 breaker/rating"


class Case(NamedTuple):
    """Readings as (series, seconds after the start, value), and the minutes they make."""

    readings: list[tuple[str, float, float]]
    until: int
    found: dict[tuple[str, int], tuple[float, float, float, float]]
    stored: list[tuple[str, int, float, float, float]] = []


def heard(first: float, last: float, series: str = OTHER) -> list[tuple[str, float, float]]:
    """A second circuit that changes every ten seconds, so that the panel counts as heard."""
    count = int((last - first) // 10)
    return [(series, first + 10 * n, 5.0) for n in range(count + 1)] + [(series, last, 5.0)] * (
        first + 10 * count != last
    )


CASES = {
    # 50 s at nothing and 10 s at 6,000 W: 1,000 W, where avg() would say 3,000.
    "weighted by time": Case(
        [(POWER, 0, 0), (POWER, 50, 6000), (POWER, 60, 0), *heard(0, 120)],
        2,
        {(POWER, 0): (60, 1000, 0, 6000), (POWER, 1): (60, 0, 0, 0)},
    ),
    "unchanged for minutes": Case(
        [(POWER, -30, 100), *heard(-30, 180)],
        3,
        {(POWER, minute): (60, 100, 100, 100) for minute in range(3)},
    ),
    # Off from 1:20 to 3:45. Nothing is known then, and 20 s are not a minute's energy.
    "restart in mid-minute": Case(
        [(POWER, 0, 300), *heard(0, 80), (POWER, 225, 600), *heard(225, 300)],
        5,
        {
            (POWER, 0): (60, 300, 300, 300),
            (POWER, 1): (20, 300, 300, 300),
            (POWER, 3): (15, 600, 600, 600),
            (POWER, 4): (60, 600, 600, 600),
        },
    ),
    # The value does not come again after the silence, but it still holds.
    "silent, then the same": Case(
        [(POWER, 0, 300), *heard(0, 60), *heard(150, 240)],
        4,
        {(POWER, 0): (60, 300, 300, 300)}
        | {(POWER, 2): (30, 300, 300, 300), (POWER, 3): (60, 300, 300, 300)},
    ),
    "short pauses are no silence": Case(
        [(POWER, 0, 300), (POWER, 59, 300), (POWER, 119, 300)],
        2,
        {(POWER, 0): (60, 300, 300, 300), (POWER, 1): (60, 300, 300, 300)},
    ),
    "silent at the end": Case(
        [(POWER, 0, 300), *heard(0, 70)],
        4,
        {(POWER, 0): (60, 300, 300, 300), (POWER, 1): (10, 300, 300, 300)},
    ),
    "a last word is kept": Case(
        [*heard(0, 70), (POWER, 70, 42)],
        3,
        {(POWER, 1): (0, 42, 42, 42)},
    ),
    "its reading is deleted": Case(
        heard(0, 60),
        1,
        {(POWER, 0): (60, 7, 7, 7)},
        [(POWER, -1, 7, 7, 7)],
    ),
    "deleted, and not constant": Case(heard(0, 60), 1, {}, [(POWER, -1, 7, 6, 8)]),
    "a new kind of number": Case(
        [("circuit 1 sensor/humidity", 0, 40), (RATING, 0, 20), *heard(0, 60)],
        1,
        {("circuit 1 sensor/humidity", 0): (60, 40, 40, 40)},
    ),
}


def at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def check(case: Case, rows: list[Any]) -> None:
    """Compare what came out, except for the circuit that only shows the panel is heard."""
    found = {
        (row["quantity"], int((row["minute"] - START).total_seconds() // 60)): (
            row["seconds"],
            row["mean"],
            row["min"],
            row["max"],
        )
        for row in rows
        if row["quantity"] != OTHER and row["minute"] >= START
    }
    assert found.keys() == case.found.keys()
    for key, expected in case.found.items():
        assert found[key] == pytest.approx(expected), key


if not TRIAL:
    pytestmark = pytest.mark.skip(reason="ENERGY_TRIAL names no database")


@pytest.fixture
async def trial(socket_enabled: None) -> AsyncIterator[Store]:
    """An empty record, in a database that is only for this."""
    assert "trial" in TRIAL
    # Tests may reach nothing but this machine; these also need the database, and only that.
    socket_allow_hosts(["127.0.0.1", os.environ["PGHOST"]])
    address = {"host": os.environ["PGHOST"], "user": os.environ["PGUSER"], "database": TRIAL}
    found = Store(address)
    # Only the tables that take part.
    parts = store.SCHEMA.split("CREATE TABLE IF NOT EXISTS ")[1:]
    needed = [
        one for one in parts if one.split()[0] in ("series", "reading", "event", "event_reading")
    ]
    with patch.object(
        store, "SCHEMA", "".join("CREATE TABLE IF NOT EXISTS " + one for one in needed)
    ):
        db = await found._db()
        await db.execute(
            "TRUNCATE series, reading, reading_minute, fact, event, event_reading CASCADE"
        )
        yield found
    await found.close()


async def fill(trial: Store, readings: list[tuple[str, float, float]]) -> None:
    known = [Series("span_local", "MAIN 40", one) for one in dict.fromkeys(r[0] for r in readings)]
    names = [one.quantity for one in known]
    batch = Batch()
    for name, seconds, value in readings:
        batch.series.append(names.index(name))
        batch.at.append(at(seconds).timestamp())
        batch.value.append(value)
    await trial.add_readings(known, batch)


async def table(trial: Store) -> list[Any]:
    return await (await trial._db()).fetch(
        "SELECT quantity, m.* FROM reading_minute m JOIN series ON id = series_id ORDER BY 1, minute"
    )


@pytest.mark.parametrize("name", CASES)
async def test_minutes(trial: Store, name: str) -> None:
    case = CASES[name]
    for quantity, minute, mean, least, most in case.stored:
        (number,) = await trial.ids([Series("span_local", "MAIN 40", quantity)])
        await (await trial._db()).execute(
            "INSERT INTO reading_minute VALUES ($1, $2, 60, $3, $4, $5)",
            at(60 * minute),
            number,
            mean,
            least,
            most,
        )
    await fill(trial, case.readings)
    until = at(60 * case.until)
    assert await trial.condense(until)
    check(case, await table(trial))
    assert await trial.condense(until) == 0


async def test_energy_across_a_restart(trial: Store) -> None:
    """300 W for 80 s, a restart, and 600 W for 75 s."""
    await fill(trial, CASES["restart in mid-minute"].readings)
    await trial.condense(at(300))
    joules = sum(
        row["mean"] * row["seconds"] for row in await table(trial) if row["quantity"] == POWER
    )
    assert joules == pytest.approx(300 * 80 + 600 * 75)


async def test_late_readings_revise_what_they_change(trial: Store) -> None:
    await fill(trial, [(POWER, 0, 100), *heard(0, 5 * 3600)])
    await trial.condense(at(5 * 3600))
    before = {(row["quantity"], row["minute"]): row["mean"] for row in await table(trial)}
    # Four hours late, so longer ago than each run looks back by itself.
    await fill(trial, [(POWER, 3630, 200), (POWER, 3660, 100)])
    assert await trial.condense(at(5 * 3600)) == 0
    assert await trial.condense(at(5 * 3600), at(3630)) == 1
    after = {(row["quantity"], row["minute"]): row["mean"] for row in await table(trial)}
    assert {key: after[key] for key in after if after[key] != before[key]} == {
        (POWER, at(3600)): 150
    }


async def test_facts_and_their_changes(trial: Store) -> None:
    await fill(
        trial,
        [
            (RATING, 0, 20),
            (RATING, 3600, 20),
            (RATING, 7200, 30),
            (RATING, 7300, 30),
            (RATING, 9000, 20),
            ("panel status/postal-code", 0, 12345),
            ("panel power-flows/battery", 0, 1),
        ],
    )
    for _ in range(2):
        await trial.condense(at(4000))
        await trial.condense(at(10_000))
    kept = await (await trial._db()).fetch(
        "SELECT quantity, at, value FROM fact JOIN series ON id = series_id ORDER BY at"
    )
    assert [tuple(row) for row in kept] == [
        (RATING, at(0), 20),
        (RATING, at(7200), 30),
        (RATING, at(9000), 20),
    ]
    assert await table(trial) == []


async def test_nothing_is_deleted_before_it_is_condensed(trial: Store) -> None:
    await fill(trial, [(POWER, 0, 100), *heard(0, 600)])
    db = await trial._db()
    week, around = timedelta(days=7), timedelta(minutes=10)
    with patch.object(trial, "_condense", side_effect=asyncpg.PostgresError("no")):
        assert await trial.tidy(week, around, None) == 12  # one circuit's minute, the other's 11
    assert await db.fetchval("SELECT count(*) FROM reading") == 62
    # The next time it condenses them itself, and only then deletes.
    assert await trial.tidy(week, around, None) == 0
    assert await db.fetchval("SELECT count(*) FROM reading") == 0
    assert {row["quantity"] for row in await table(trial)} == {POWER, OTHER}


async def test_deletion_makes_no_minute_worse(trial: Store) -> None:
    """A value that changed just before midnight, and whose reading is deleted."""
    midnight = 14 * 3600
    await fill(
        trial,
        [
            (POWER, midnight - 90, 100),
            (POWER, midnight - 30, 200),
            *heard(midnight - 85, midnight + 295),
        ],
    )
    until = at(midnight + 300)
    await trial.condense(until)
    before = [tuple(row) for row in await table(trial)]
    await (await trial._db()).execute(
        "SELECT drop_chunks('reading', older_than => $1::timestamptz)", at(midnight)
    )
    assert await trial.condense(until, at(0)) == 0
    assert [tuple(row) for row in await table(trial)] == before
