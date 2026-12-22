"""Set-up: where the energy database is."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import asyncpg
import probatio as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import DOMAIN
from .store import UNAVAILABLE, Store

FORM = vol.Schema(
    {
        vol.Required("host"): str,
        vol.Required("database"): str,
        vol.Required("user"): str,
        vol.Required("password"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }
)


async def _problem(settings: Mapping[str, Any]) -> str | None:
    """Try the database; name what is wrong."""
    store = Store(settings)
    try:
        await store.open()
    except asyncpg.InvalidAuthorizationSpecificationError:
        return "invalid_auth"
    except UNAVAILABLE:
        return "cannot_connect"
    finally:
        await store.close()
    return None


class EnergyBrokerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the database, now or when it changes."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Set the broker up."""
        errors = {}
        if user_input is not None:
            if (problem := await _problem(user_input)) is None:
                return self.async_create_entry(title="Energy broker", data=user_input)
            errors["base"] = problem
        return self._form("user", user_input or {"database": "energy", "user": "energy"}, errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or the password."""
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            if (problem := await _problem(user_input)) is None:
                return self.async_update_reload_and_abort(entry, data=user_input)
            errors["base"] = problem
        return self._form("reconfigure", user_input or entry.data, errors)

    def _form(
        self, step: str, shown: Mapping[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult:
        shown = {key: value for key, value in shown.items() if key != "password"}
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(FORM, shown),
            errors=errors,
        )
