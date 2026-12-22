"""The averages and what is calculated from them."""

from __future__ import annotations

from custom_components.energy_broker.power import (
    BATTERY,
    GRID,
    LOAD,
    SOLAR,
    Means,
    house,
    names,
    wanted,
)
from custom_components.energy_broker.statistics import describe
from custom_components.energy_broker.store import Series


def local(quantity: str, name: str | None = None, *spaces: int, device: str = "MAIN 40") -> Series:
    return Series("span_local", device, quantity, name, spaces or None)


MAIN = local("lugs upstream meter/active-power")
BESS = local("bess meter/active-power")
FLOW = local("panel power-flows/grid")
POOL = local("circuit 14/16 meter/active-power", "Pool", 14, 16)


def test_a_value_holds_until_the_next() -> None:
    means = Means()
    means.add(1, 0, 100)
    means.add(1, 45, 300)
    means.add(2, 30, 8)
    assert means.take(60) == {1: 150, 2: 8}
    assert means.take(120) == {1: 300, 2: 8}


def test_measured_afternoon() -> None:
    found = house({MAIN: 4340, BESS: -3113, FLOW: -3053, POOL: -228.4}, daylight=True)
    assert found[SOLAR] == 1287
    assert found[LOAD] == 1227
    assert (found[GRID], found[BATTERY], found[POOL]) == (3053, 3113, 228)


def test_no_solar_at_night_and_none_made_up() -> None:
    assert house({MAIN: 900, FLOW: -800}, daylight=False)[SOLAR] == 0
    assert SOLAR not in house({MAIN: 900}, daylight=True)
    other = local("panel power-flows/grid", device="MAIN 16")
    assert not wanted(other)
    assert wanted(FLOW) and wanted(POOL) and wanted(MAIN)
    assert not wanted(local("circuit 14/16 meter/current"))


def test_names_tell_two_alike_apart() -> None:
    one, two = local("a", "Outlets", 14), local("b", "Outlets", 18)
    assert names([one, two, POOL]) == {one: "Outlets (14)", two: "Outlets (18)", POOL: "Pool"}


def test_statistics_keep_their_id_when_a_circuit_is_renamed() -> None:
    battery = Series("house", "MAIN 40", "circuit 1/3", "Battery", (1, 3))
    solar = Series("house", "house", "solar", "Solar")
    found = describe([POOL, battery, solar])
    assert found[POOL, False] == ("energy_broker:main_40_14_16", "Pool")
    assert describe([POOL._replace(name="Pump")])[POOL._replace(name="Pump"), False][0] == (
        "energy_broker:main_40_14_16"
    )
    assert found[battery, True][0] == "energy_broker:battery_discharged"
    assert found[solar, False][0] == "energy_broker:solar"
