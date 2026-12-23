"""What the house's energy costs, for the card that shows it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import probatio as vol
from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import async_get_integration

from . import utility
from .power import names
from .store import BATTERY_NAME, UNAVAILABLE, Series

DOMAIN = "energy_broker"
CARD = "/energy_broker/costs-card.js"


async def register(hass: HomeAssistant) -> None:
    """Offer the costs, and the card where there is a frontend to show it."""
    websocket_api.async_register_command(hass, send_costs)
    if "frontend" in hass.config.components:
        file = Path(__file__).parent / "costs-card.js"
        await hass.http.async_register_static_paths([StaticPathConfig(CARD, str(file))])
        version = (await async_get_integration(hass, DOMAIN)).version
        add_extra_js_url(hass, f"{CARD}?v={version}")


@websocket_api.websocket_command(
    {
        vol.Required("type"): "energy_broker/costs",
        vol.Required("start"): cv.datetime,
        vol.Required("end"): cv.datetime,
    }
)
@websocket_api.async_response
async def send_costs(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Answer with the energy and money between two times."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Energy broker is not loaded")
        return
    start, end = msg["start"], msg["end"]
    try:
        house, rows = await entries[0].runtime_data.store.costs(start, end, hass.config.time_zone)
    except UNAVAILABLE:
        connection.send_error(msg["id"], websocket_api.ERR_HOME_ASSISTANT_ERROR, "No database")
        return
    circuits: dict[Series, dict[str, Any]] = {}
    for one, period, kwh, cost, extra in rows:
        if one.name != BATTERY_NAME:
            found = circuits.setdefault(one, {"kwh": 0.0, "extra": 0.0, "cost": {}})
            found["kwh"] += kwh
            found["extra"] += extra
            found["cost"][period] = cost
    called = names(circuits)
    connection.send_result(
        msg["id"],
        {
            "house": house,
            "gas": await utility.gas(hass, start, end),
            "circuits": [{"name": called[one], **found} for one, found in circuits.items()],
        },
    )
