"""SPAN's metered energy by the minute: the check on the live readings, and the repair.

SPAN keeps minutes for about 36 days. They come through the SPAN account already linked to
each panel in the SPAN integration, and agree with the panels' own counters.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .span_local import coordinator, model
from .store import Interval, Series, Store

SOURCE = "span_cloud"
MINUTE = 60
KEPT = timedelta(days=36)
# Some minutes reach SPAN late, so each run starts this long before the record's end.
OVERLAP = timedelta(days=1)
WINDOW = timedelta(hours=6)

# SPAN's house figures, as (into, out of) pairs where it meters both directions.
SITE_FLOWS: dict[str, tuple[str, str | None]] = {
    "grid": ("grid_import", "grid_export"),
    "home": ("home_import", "home_export"),
    "battery": ("battery_import", "battery_export"),
    "solar_to_grid": ("solar_to_grid", None),
    "solar_to_home": ("solar_to_home", None),
    "solar_to_battery": ("solar_to_battery", None),
    "battery_to_home": ("battery_to_home", None),
    "grid_to_home": ("grid_to_home", None),
}


def intervals(fetched: Mapping[str, Iterable[Any]], now: datetime) -> list[Interval]:
    """SPAN's kWh buckets as Wh, leaving out the minute still being counted."""
    now_ms = now.timestamp() * 1000
    out = []
    for meter, buckets in fetched.items():
        flows = SITE_FLOWS if meter == "site" else {meter: ("import", "export")}
        for bucket in buckets:
            if bucket.end_ms > now_ms or bucket.end_ms - bucket.start_ms != MINUTE * 1000:
                continue
            start = datetime.fromtimestamp(bucket.start_ms / 1000, UTC)
            for quantity, (into, back) in flows.items():
                # SPAN leaves out a direction in which nothing flowed.
                if into in bucket.values or back in bucket.values:
                    out.append(
                        Interval(
                            quantity,
                            start,
                            MINUTE,
                            bucket.values.get(into, 0.0) * 1000,
                            bucket.values.get(back, 0.0) * 1000 if back else None,
                        )
                    )
    return out


async def sync(hass: HomeAssistant, entry: ConfigEntry, store: Store) -> int:
    """Bring one panel's minutes up to date; return how many were new or revised."""
    # Imported here: the SPAN integration loads its cloud client only when asked.
    from custom_components.span_panel.cloud.link import (  # noqa: PLC0415
        async_linked_cloud_panel,
        cloud_account,
    )
    from custom_components.span_panel.cloud.span_client.cloud_history import (  # noqa: PLC0415
        Resolution,
    )

    source = coordinator(entry)
    if source is None or cloud_account(entry) is None:
        return 0
    device = model(source.client.adapter)
    now = dt_util.utcnow()
    end = await store.latest_energy(SOURCE, device, MINUTE)
    start = max(end - OVERLAP, now - KEPT) if end else now - KEPT
    changed = 0
    async with async_linked_cloud_panel(hass, entry, source.data) as panel:
        while start < now:
            until = min(start + WINDOW, now)
            history, labels = await panel.client.fetch_history(
                int(start.timestamp() * 1000),
                int(until.timestamp() * 1000),
                Resolution.MINUTELY,
                hass.config.time_zone,
            )
            await store.ids(
                Series(SOURCE, device, circuit, name, tuple(spaces))
                for circuit, (name, spaces) in labels.items()
            )
            rows = await hass.async_add_executor_job(
                intervals, {meter: found.values() for meter, found in history.items()}, now
            )
            changed += await store.add_energy(SOURCE, device, rows)
            start = until
    return changed
