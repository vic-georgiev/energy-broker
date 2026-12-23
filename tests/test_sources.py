"""What each source's figures become."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from ebus_panel_sim import load_reference_capture

from custom_components.energy_broker import span_cloud, utility
from custom_components.energy_broker.minutes import PRIVATE
from custom_components.energy_broker.span_local import PanelTap, devices, number
from custom_components.energy_broker.store import Series

from .panel import adapter, publish

PANELS = [f"r202639-{one}" for one in "abcde"] + [f"r202645-{one}" for one in "aceg"]


class Heard:
    """Stands in for the broker."""

    def __init__(self) -> None:
        self.series: list[Series] = []
        self.readings: list[tuple[int, float]] = []
        self.tap = PanelTap(
            self.number, lambda series, _at, value: self.readings.append((series, value))
        )

    def number(self, series: Series) -> int:
        if series not in self.series:
            self.series.append(series)
        return self.series.index(series)


@pytest.mark.parametrize("name", PANELS)
def test_every_number_but_the_location_is_its_own_series(name: str) -> None:
    heard = Heard()
    heard.tap.watch(adapter(name))
    expected = [
        value
        for device in load_reference_capture(name).tree.values()
        for topic, value in device.properties.items()
        if number(value) is not None and topic not in PRIVATE
    ]
    assert not [one for one in heard.series if one.quantity.endswith(PRIVATE)]
    assert len(heard.readings) == len(expected)
    assert len({one.quantity for one in heard.series}) == len(expected)
    assert sorted(value for _, value in heard.readings) == sorted(float(one) for one in expected)


def test_labels_carry_no_ids() -> None:
    panel = adapter()
    labels = devices(panel)
    assert labels[panel._serial_number][0] == "panel"
    assert not any(device_id in label for device_id in labels for label, _, _ in labels.values())


def test_a_change_is_heard_once_and_a_rebuilt_adapter_is_followed() -> None:
    heard, first, second = Heard(), adapter(), adapter()
    heard.tap.watch(first)
    heard.tap.watch(first)
    heard.readings.clear()
    publish(first, "1234.5")
    assert [value for _, value in heard.readings] == [1234.5]
    heard.tap.watch(second)
    heard.readings.clear()
    publish(first, "1.0")
    publish(second, "2.0")
    assert [value for _, value in heard.readings] == [2.0]


@pytest.mark.parametrize("value", [None, "", "true", "nan", "inf", "OPEN"])
def test_only_numbers_are_readings(value: str | None) -> None:
    assert number(value) is None


def bucket(start: int, seconds: int = 60, **values: float) -> Any:
    return SimpleNamespace(start_ms=start * 1000, end_ms=(start + seconds) * 1000, values=values)


def test_cloud_minutes() -> None:
    """The unfinished minute and other lengths stay out; an absent direction is zero."""
    now = datetime.fromtimestamp(150, UTC)
    rows = span_cloud.intervals(
        {
            "circuit-1": [
                bucket(0, export=0.002),
                bucket(60, 3600, **{"import": 1.0}),
                bucket(120, **{"import": 1.0}),
            ],
            "site": [bucket(0, grid_import=0.001, solar_to_home=0.003)],
        },
        now,
    )
    assert [(row.quantity, row.wh_in, row.wh_out) for row in rows] == [
        ("circuit-1", 0.0, 2.0),
        ("grid", 1.0, 0.0),
        ("solar_to_home", 3.0, None),
    ]


def test_utility_days_then_hours() -> None:
    """The first total is the base, and a 23-hour day is still a day."""
    hour, day = utility.HOUR, utility.DAY
    sums = [(0, 5.0), (day, 9.0), (day + 23 * hour, 10.0), (day + 24 * hour, 10.5)]
    assert utility.usage(sums) == {
        day: (day, 4.0),
        day + 23 * hour: (hour, 1.0),
        day + 24 * hour: (hour, 0.5),
    }


def test_utility_units_and_directions() -> None:
    smud, gas = utility.METERS
    hour = utility.HOUR
    into, back = [(0, 2.0), (hour, 3.0)], [(0, 0.0), (hour, 0.25)]
    assert [row[2:] for row in utility.intervals(smud, into, back)] == [(hour, 1000.0, 250.0)]
    assert [row[2:] for row in utility.intervals(gas, into, [])] == [(hour, 29_307.1, None)]
