"""One-minute averages of the live power, and the solar and house load that follow from them."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from .store import HOUSE, Series

_CIRCUIT = re.compile(r"circuit .+ meter/active-power")
_MAIN = "lugs upstream meter/active-power"
_BATTERY = "bess meter/active-power"
_GRID = "panel power-flows/grid"

GRID = Series("house", "house", "grid", "Grid")
BATTERY = Series("house", "house", "battery", "Battery")
SOLAR = Series("house", "house", "solar", "Solar")
LOAD = Series("house", "house", "load", "House load")


def wanted(series: Series) -> bool:
    """Whether a series is averaged."""
    return (
        series.quantity == _MAIN
        or _CIRCUIT.fullmatch(series.quantity) is not None
        or (series.device == HOUSE and series.quantity in (_BATTERY, _GRID))
    )


def names(circuits: Iterable[Series]) -> dict[Series, str]:
    """Name circuits as the SPAN app does, with their breakers where a name is used twice."""
    found = {one: one.name or one.quantity for one in circuits}
    return {
        one: f"{name} ({'/'.join(map(str, one.spaces or ()))})"
        if list(found.values()).count(name) > 1
        else name
        for one, name in found.items()
    }


class Means:
    """Averages over time: a value holds until the next one."""

    def __init__(self) -> None:
        """Start empty."""
        self._now: dict[int, tuple[float, float]] = {}
        self._sums: dict[int, tuple[float, float]] = {}

    def add(self, series: int, at: float, value: float) -> None:
        """Take one reading."""
        self._close(series, at)
        self._now[series] = (at, value)

    def forget(self, series: int) -> None:
        """Drop a series that ended."""
        self._now.pop(series, None)
        self._sums.pop(series, None)

    def take(self, at: float) -> dict[int, float]:
        """Return each average since the last call, and start again."""
        for series in self._now:
            self._close(series, at)
        out = {series: total / length for series, (length, total) in self._sums.items() if length}
        self._sums.clear()
        return out

    def _close(self, series: int, at: float) -> None:
        if series in self._now:
            since, value = self._now[series]
            length, total = self._sums.get(series, (0.0, 0.0))
            self._sums[series] = (length + at - since, total + value * (at - since))
            self._now[series] = (at, value)


def house(means: Mapping[Series, float], daylight: bool) -> dict[Series, int]:
    """Whole watts, positive for use, for import and for charging, with what is calculated.

    The battery is behind the panel's main meter and solar joins ahead of it. So solar is
    what the main meter counts beyond the grid, and the house uses what the battery does not.
    """
    out: dict[Series, float] = {}
    flows: dict[str, float] = {}
    for series, watts in means.items():
        if series.quantity == _MAIN:
            out[series._replace(name=f"{series.device.capitalize()} main")] = watts
        elif series.quantity not in (_BATTERY, _GRID):
            out[series] = -watts
        if series.device == HOUSE:
            flows[series.quantity] = watts
    main, battery, grid = (flows.get(one) for one in (_MAIN, _BATTERY, _GRID))
    if grid is not None:
        out[GRID] = -grid
    if battery is not None:
        out[BATTERY] = -battery
    if main is not None and grid is not None:
        out[SOLAR] = max(main + grid, 0) if daylight else 0
    if main is not None and battery is not None:
        out[LOAD] = max(main + battery, 0)
    return {series: round(watts) for series, watts in out.items()}
