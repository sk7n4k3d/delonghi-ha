"""Config flow for De'Longhi Coffee integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResult

from .api import DeLonghiApi, DeLonghiApiError, DeLonghiAuthError, DeLonghiRegionNotSupportedError
from .const import CONF_REGION, DOMAIN, REGIONS
from .logger import get_logger

CONF_DIAGNOSTIC_MODE = "diagnostic_mode"

_LOGGER = get_logger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_REGION, default="EU"): vol.In({key: cfg["name"] for key, cfg in REGIONS.items()}),
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

STEP_REAUTH_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): str,
    }
)


class DeLonghiCoffeeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for De'Longhi Coffee."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._reauth_entry: config_entries.ConfigEntry | None = None
        # Carried between async_step_user and async_step_select_device when
        # an account exposes more than one coffee machine.
        self._pending_creds: dict[str, Any] = {}
        self._coffee_devices: list[dict[str, Any]] = []

    def _entry_data_for(self, device: dict[str, Any]) -> dict[str, Any]:
        """Build the config-entry data payload for a chosen coffee device."""
        return {
            CONF_EMAIL: self._pending_creds[CONF_EMAIL],
            CONF_PASSWORD: self._pending_creds[CONF_PASSWORD],
            CONF_REGION: self._pending_creds[CONF_REGION],
            "dsn": device["dsn"],
            "model": device.get("oem_model") or device.get("model") or "unknown",
            "device_name": device.get("product_name"),
            "sw_version": device.get("sw_version"),
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            region = user_input[CONF_REGION]
            # Own the session lifetime: every flow attempt (including the
            # ones that end in an error form or a created entry) must close
            # the requests.Session opened here — repeated failed adds used to
            # leak one keep-alive pool per attempt (audit 2026-11-05).
            api = DeLonghiApi(
                user_input[CONF_EMAIL],
                user_input[CONF_PASSWORD],
                region=region,
            )
            try:
                await self.hass.async_add_executor_job(api.authenticate)
                devices = await self.hass.async_add_executor_job(api.get_devices)
                coffee = await self.hass.async_add_executor_job(api.coffee_devices)

                if not devices:
                    errors["base"] = "no_devices"
                elif not coffee:
                    # Account has appliances but none look like a coffee
                    # machine (e.g. only a Pinguino A/C) — issue #30.
                    errors["base"] = "no_coffee_machine"
                else:
                    # Unique per DEVICE, not per account email — a multi-machine
                    # account (Eletta + PrimaDonna) must be able to add a
                    # second entry; unique_id=email aborted the flow before the
                    # device picker could even show (audit C2). Single-machine
                    # accounts set the DSN unique_id right away so adding the
                    # same machine twice still aborts.
                    if len(coffee) == 1:
                        await self.async_set_unique_id(coffee[0]["dsn"])
                        self._abort_if_unique_id_configured()
                    # Multi-machine: the picker step sets the unique_id per
                    # chosen DSN. We deliberately do NOT abort on the email
                    # here — same account, several machines is legitimate.

                    self._pending_creds = {
                        CONF_EMAIL: user_input[CONF_EMAIL],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_REGION: region,
                    }
                    self._coffee_devices = coffee

                    if len(coffee) > 1:
                        return await self.async_step_select_device()

                    device = coffee[0]
                    return self.async_create_entry(
                        title=f"De'Longhi {device.get('product_name', device['dsn'])}",
                        data=self._entry_data_for(device),
                    )
            except DeLonghiRegionNotSupportedError:
                errors["base"] = "china_region_not_supported"
            except DeLonghiAuthError:
                errors["base"] = "invalid_auth"
            except DeLonghiApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001 — config flows must never surface unhandled exceptions to the user
                _LOGGER.exception("Unexpected error during config flow")
                errors["base"] = "unknown"
            finally:
                api.close()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_select_device(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Let the user pick which coffee machine to add (multi-machine accounts)."""
        if user_input is not None:
            dsn = user_input["dsn"]
            device = next((d for d in self._coffee_devices if d["dsn"] == dsn), None)
            if device is not None:
                # Per-device unique_id — see async_step_user (audit C2).
                await self.async_set_unique_id(device["dsn"])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"De'Longhi {device.get('product_name', device['dsn'])}",
                    data=self._entry_data_for(device),
                )

        choices = {d["dsn"]: f"{d.get('product_name') or d['dsn']} ({d['dsn']})" for d in self._coffee_devices}
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema({vol.Required("dsn"): vol.In(choices)}),
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Handle reauth when credentials become invalid."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None and self._reauth_entry is not None:
            email = self._reauth_entry.data[CONF_EMAIL]
            region = self._reauth_entry.data.get(CONF_REGION, "EU")
            password = user_input[CONF_PASSWORD]

            api = DeLonghiApi(email, password, region=region)
            try:
                await self.hass.async_add_executor_job(api.authenticate)

                self.hass.config_entries.async_update_entry(
                    self._reauth_entry,
                    data={**self._reauth_entry.data, CONF_PASSWORD: password},
                )
                await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

            except DeLonghiRegionNotSupportedError:
                errors["base"] = "china_region_not_supported"
            except DeLonghiAuthError:
                errors["base"] = "invalid_auth"
            except DeLonghiApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001 — reauth flow must never surface unhandled exceptions to the user
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = "unknown"
            finally:
                api.close()  # same session-leak fix as async_step_user

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={"email": self._reauth_entry.data[CONF_EMAIL] if self._reauth_entry else ""},
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> DeLonghiOptionsFlow:
        """Get the options flow for this handler."""
        return DeLonghiOptionsFlow(config_entry)


class DeLonghiOptionsFlow(config_entries.OptionsFlow):
    """Handle options for De'Longhi Coffee."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Manage the options."""
        if user_input is not None:
            # Apply diagnostic mode to coordinator
            data = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id, {})
            coordinator = data.get("coordinator")
            if coordinator:
                coordinator.diagnostic_mode = user_input.get(CONF_DIAGNOSTIC_MODE, False)
            return self.async_create_entry(title="", data=user_input)

        current = self._config_entry.options.get(CONF_DIAGNOSTIC_MODE, False)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_DIAGNOSTIC_MODE, default=current): bool,
                }
            ),
        )
