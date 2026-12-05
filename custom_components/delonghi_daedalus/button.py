"""Device-page controls for the opt-in Daedalus actions."""

from __future__ import annotations

import time

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import DaedalusError
from .brew_pilot import (
    async_read_espresso_ready,
    espresso_parameters,
    espresso_request_id,
    pilot_connected,
    pilot_enabled,
    ready_for_espresso,
)
from .const import CONF_AROMATIC_WARMUP_PENDING, CONF_JWT, CONF_SERIAL_NUMBER, CONF_SESSION_TOKEN, DOMAIN
from .coordinator import DaedalusCoordinator
from .entity import DaedalusEntity
from .warmup import WarmupError
from .warmup_action import ATTR_CONFIG_ENTRY_ID, SERVICE_WARM_UP, has_unique_warmup_serial, warmup_enabled
from .warmup_state import entry_lock, is_pending, save_pending


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Add a button only for an opted-in, uniquely configured machine."""
    serial = entry.data.get(CONF_SERIAL_NUMBER)
    if pilot_enabled(entry):
        try:
            pending = await is_pending(hass, entry.entry_id, action="brew")
        except WarmupError:
            pending = True
        async_add_entities([DaedalusBrewButton(hass.data[DOMAIN][entry.entry_id], pending=pending)])
    if (
        entry.disabled_by is None
        and warmup_enabled(entry)
        and entry.data.get(CONF_SESSION_TOKEN)
        and isinstance(serial, str)
        and serial.strip()
        and has_unique_warmup_serial(hass, serial)
    ):
        coordinator: DaedalusCoordinator = hass.data[DOMAIN][entry.entry_id]
        async_add_entities([DaedalusWarmupButton(coordinator, entry)])


class DaedalusWarmupButton(DaedalusEntity, ButtonEntity):
    """Route a physical machine's button through the existing admin service."""

    _attr_has_entity_name = True
    _attr_translation_key = SERVICE_WARM_UP

    def __init__(self, coordinator: DaedalusCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, key=SERVICE_WARM_UP)
        self._entry = entry

    @property
    def available(self) -> bool:
        """Keep a stale button unusable while its entry reloads."""
        return (
            self._entry.disabled_by is None
            and warmup_enabled(self._entry)
            and bool(self._entry.data.get(CONF_SESSION_TOKEN))
            and not self._entry.data.get(CONF_AROMATIC_WARMUP_PENDING)
        )

    async def async_press(self) -> None:
        """Request warm-up with the original entity service context."""
        context = self._context
        if context is None or not self.enabled or not self.available:
            raise HomeAssistantError("Warm-up is unavailable for this machine.")
        await self.hass.services.async_call(
            DOMAIN,
            SERVICE_WARM_UP,
            {ATTR_CONFIG_ENTRY_ID: self._entry.entry_id},
            blocking=True,
            context=context,
        )


class DaedalusBrewButton(DaedalusEntity, ButtonEntity):
    """Run a single owner-verified Espresso command on the pinned LAN connection."""

    _attr_translation_key = "brew"

    def __init__(self, coordinator: DaedalusCoordinator, *, pending: bool) -> None:
        super().__init__(coordinator, key="brew")
        self._pending = pending
        self._sending = False
        self._acknowledged_at: int | None = None

    def _may_send(self, stamp: int | float) -> bool:
        return not self._pending or (self._acknowledged_at is not None and stamp > self._acknowledged_at)

    @property
    def available(self) -> bool:
        cloud = (self.coordinator.data or {}).get("cloud") or {}
        stamp = cloud.get("status_reported_at", {}).get("Status")
        return (
            super().available
            and not self._sending
            and pilot_connected(self.coordinator)
            and ready_for_espresso(cloud.get("status_flat", {}), stamp)
            and self._may_send(stamp)
        )

    async def _save_pending(self, pending: bool) -> None:
        entry = self.coordinator.entry
        try:
            await save_pending(self.hass, entry.entry_id, pending, action="brew")
        except WarmupError:
            raise HomeAssistantError("The brew attempt could not be recorded.") from None
        self._pending = pending

    async def async_press(self) -> None:
        coordinator = self.coordinator
        entry = coordinator.entry
        context = self._context
        user = await self.hass.auth.async_get_user(context.user_id) if context and context.user_id else None
        if user is None or not user.is_admin:
            raise HomeAssistantError("The brew pilot requires a Home Assistant administrator.")
        if not has_unique_warmup_serial(self.hass, coordinator.serial_number):
            raise HomeAssistantError("Brew requires one configuration entry for the machine.")
        lock = entry_lock(self.hass, entry.entry_id)
        if lock.locked() or not self.enabled or not self.available or entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError("Brew is unavailable. Check the machine and its last status report.")
        async with lock:
            self._sending = True
            self.async_write_ha_state()
            try:
                await self._async_brew()
            finally:
                self._sending = False
                self.async_write_ha_state()

    async def _async_brew(self) -> None:
        coordinator = self.coordinator
        entry = coordinator.entry
        lan = coordinator.lan_connection
        jwt = entry.data[CONF_JWT]
        status, stamp = await async_read_espresso_ready(coordinator)
        if not self._may_send(stamp):
            raise HomeAssistantError("The previous brew is awaiting a new Idle report.")
        # A marker that survives reload and restart prevents another dispatch if
        # Home Assistant loses the command reply or shuts down after sending.
        await self._save_pending(True)
        self._acknowledged_at = None
        if (
            lan is None
            or lan is not coordinator.lan_connection
            or entry.state is not ConfigEntryState.LOADED
            or entry.data.get(CONF_JWT) != jwt
            or not pilot_enabled(entry)
            or not ready_for_espresso(status, stamp)
        ):
            await self._save_pending(False)
            raise HomeAssistantError("Machine readiness changed. No brew request was sent.")
        try:
            reply = await lan.request_reply(
                request_id=espresso_request_id(),
                message="BeverageRequest",
                reply_message="BeverageRequestResponse",
                params=espresso_parameters(),
            )
        except (DaedalusError, OSError, TimeoutError):
            reply = {}
        profile_id, recipe_id = reply.get("ProfileId"), reply.get("RecipeId")
        if (
            reply.get("AppId") == "MCL"
            and type(profile_id) is int
            and type(recipe_id) is int
            and profile_id == recipe_id == 1
        ):
            if reply.get("Response") == "OK":
                self._acknowledged_at = int(time.time())
                return
            if reply.get("Response") == "KO":
                await self._save_pending(False)
                raise HomeAssistantError("The machine rejected the brew request.")
        raise HomeAssistantError("Brew delivery is uncertain. Check the machine before re-enabling the pilot.")
