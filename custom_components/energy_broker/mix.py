"""What a kWh used in the house really cost: grid, solar and battery together."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import NamedTuple

# Tesla's figures for a Powerwall 3 with one expansion pack: what it holds, and what comes back of what goes in.
CAPACITY = 27.0
RETURNED = 0.89


class Flow(NamedTuple):
    """An hour's price from the grid, and its energy in kWh."""

    start: datetime
    buy: float
    bought: float | None
    sold: float | None
    solar: float | None
    charged: float | None
    discharged: float | None


def used_prices(flows: Iterable[Flow]) -> Iterator[tuple[datetime, float]]:
    """Give each hour the average price of the energy used in it, in order of time.

    The grid costs its price, and solar nothing. What is sold is solar first; it has its own
    credit. The battery passes on what charging it cost, with what is lost on the way in and out.
    What it uses while idle, about 1 kWh a day, is its own cost and not that of what runs later.
    """
    held = paid = 0.0
    for flow in flows:
        bought, sold, solar = flow.bought or 0.0, flow.sold or 0.0, flow.solar or 0.0
        charged, discharged = flow.charged or 0.0, flow.discharged or 0.0
        drawn = paid * min(discharged / held, 1.0) if held else 0.0
        held, paid = max(held - discharged, 0.0), paid - drawn
        from_battery = max(discharged - max(sold - solar, 0.0), 0.0)
        supply = bought + max(solar - sold, 0.0) + from_battery
        price = flow.buy
        # Without the solar the hour is not known, so the grid's price stands.
        if supply > 0 and flow.solar is not None:
            battery = drawn * from_battery / discharged if discharged else 0.0
            price = (bought * flow.buy + battery) / supply
        held, paid = held + charged * RETURNED, paid + charged * price
        if held > CAPACITY:  # the rest was the idle use
            held, paid = CAPACITY, paid * CAPACITY / held
        yield flow.start, price
