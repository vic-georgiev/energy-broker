"""Which rate plan the utility says holds.

Opower's daily costs can name the plan in each part, as in 'ON_PEAK+RT02/TOD'. Home Assistant's
integration does not keep that, so its connection is asked once more after each of its updates.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .rates import CODES, Plan, plan_on

UTILITY = "smud"
LOOK_BACK = timedelta(days=35)
CODE = re.compile(r"\+(\w+)/")


class Verdict(NamedTuple):
    """What to record, or the code that the record cannot be brought in line with."""

    plan: Plan | None = None
    unclear: str | None = None


def connection(hass: HomeAssistant) -> Any | None:
    """Return the coordinator of the utility's Opower entry, once it is loaded."""
    for entry in hass.config_entries.async_loaded_entries("opower"):
        if entry.runtime_data.api.utility.subdomain() == UTILITY:
            return entry.runtime_data
    return None


async def reported(coordinator: Any) -> list[tuple[date, str]]:
    """Return the plan's code for each day the utility names one, oldest first."""
    # Comes with the Opower integration.
    from opower import AggregateType  # type: ignore[import-not-found]  # noqa: PLC0415

    now = dt_util.now()
    found = set()
    for account in await coordinator.api.async_get_accounts():
        if account.meter_type.name != "ELEC":
            continue
        for read in await coordinator.api.async_get_cost_reads(
            account, AggregateType.DAY, now - LOOK_BACK, now
        ):
            for part in read.read_components:
                if code := CODE.search(part.day_part or ""):
                    found.add((dt_util.as_local(read.start_time).date(), code[1]))
    return sorted(found)


def judge(known: Sequence[Plan], codes: Sequence[tuple[date, str]]) -> Verdict:
    """Compare what the utility reports with the record."""
    if not codes or not known:
        return Verdict()
    code = codes[-1][1]
    before = [day for day, other in codes if other != code]
    since = min(day for day, one in codes if one == code and (not before or day > before[-1]))
    held = plan_on(known, codes[-1][0])
    if (name := CODES.get(code)) == held.name:
        # A bill, or the utility itself, has said so already.
        return Verdict() if held.confirmed != "assumed" else Verdict(Plan(since, name, "utility"))
    # Without the last day of the old plan, the day it changed is not known.
    if name is None or not before:
        return Verdict(unclear=code)
    return Verdict(Plan(since, name, "utility"))
