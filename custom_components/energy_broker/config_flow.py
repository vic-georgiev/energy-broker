"""Set-up: where the energy database is. Settings: the rate plan and how long data stays."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import asyncpg
import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import DEFAULTS, DOMAIN, EVENT_MINUTES, MINUTE_DAYS, PLAN, READING_DAYS
from .rates import PLANS
from .store import UNAVAILABLE, Store

FORM = vol.Schema(
    {
        vol.Required("host"): str,
        vol.Required("database"): str,
        vol.Required("user"): str,
        vol.Required("password"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }
)


def _number(least: int, most: int, unit: str, mode: NumberSelectorMode) -> Any:
    return vol.All(
        NumberSelector(
            NumberSelectorConfig(min=least, max=most, step=1, unit_of_measurement=unit, mode=mode)
        ),
        vol.Coerce(int),
    )


# SPAN's own minutes must stay as long as the hours are still corrected from them.
LEAST_MINUTE_DAYS = 60
SETTINGS = vol.Schema(
    {
        vol.Required(PLAN): SelectSelector(
            SelectSelectorConfig(
                options=list(PLANS), mode=SelectSelectorMode.LIST, translation_key=PLAN
            )
        ),
        vol.Required(READING_DAYS): _number(1, 90, "days", NumberSelectorMode.SLIDER),
        vol.Required(EVENT_MINUTES): _number(1, 60, "minutes", NumberSelectorMode.SLIDER),
        vol.Required(MINUTE_DAYS): _number(0, 3650, "days", NumberSelectorMode.BOX),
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

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SettingsFlow:
        """Offer the settings."""
        return SettingsFlow()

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


class SettingsFlow(OptionsFlowWithReload):
    """The rate plan, and how long data stays."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the settings and take the changes."""
        errors = {}
        if user_input is not None:
            if not 0 < user_input[MINUTE_DAYS] < LEAST_MINUTE_DAYS:
                return self.async_create_entry(data=user_input)
            errors[MINUTE_DAYS] = "minutes_needed"
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                SETTINGS, user_input or {**DEFAULTS, **self.config_entry.options}
            ),
            errors=errors,
        )
