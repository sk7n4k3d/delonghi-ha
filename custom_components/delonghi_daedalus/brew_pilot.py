"""Readiness and the single verified ECAM47080 Espresso request."""

from __future__ import annotations

import asyncio
import secrets
import string
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError

from .cloud import (
    CloudTelemetryError,
    ShadowClient,
    _directory_presence,
    flatten_shadow,
    machine_model_code,
    reported_field_timestamp,
)
from .const import (
    CLOUD_POLL_SECONDS,
    CONF_BREW_PILOT,
    CONF_CLOUD_TELEMETRY,
    CONF_JWT,
    CONF_LAN_TLS_FINGERPRINT,
    CONF_MODEL,
    CONF_POOL,
    GIGYA_POOL_EU,
)
from .coordinator import DaedalusCoordinator
from .warmup import WarmupError, _reported, fetch_owned_device

_FIRMWARE = {"FWWiFiVersion": "1.1.25", "DLAWSAgentVersion": "1.0.9"}
_REQUIRED_ALARMS = ("TankLevel", "TankPresence", "NoCoffee", "Waste", "General")
_ACCESSORY_PERIPHERALS = ("WaterSpout", "HotJug", "Jug")
RECIPE_OPTION = "espresso"
PROFILE_OPTION = "profile_1"


def _pilot_model(value: object) -> bool:
    model = machine_model_code(value)
    return model is not None and model.replace(".", "") == "ECAM47080"


def pilot_supported(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_POOL) == GIGYA_POOL_EU and _pilot_model(entry.data.get(CONF_MODEL))


def pilot_enabled(entry: ConfigEntry) -> bool:
    return bool(
        pilot_supported(entry)
        and entry.disabled_by is None
        and entry.data.get(CONF_BREW_PILOT) is True
        and entry.data.get(CONF_CLOUD_TELEMETRY)
        and entry.data.get(CONF_LAN_TLS_FINGERPRINT)
    )


def ready_for_espresso(status: dict[str, Any], stamp: int | float | None) -> bool:
    """Require the observed ready state, clear alarms and the standard spout."""
    now = time.time()
    return (
        type(stamp) in (int, float)
        and now - CLOUD_POLL_SECONDS <= stamp <= now
        and status.get("Status") == "Idle"
        and type(status.get("CurrMode")) is int
        and status.get("CurrMode") == 7
        and status.get("peripherals.TankPresence") is True
        and status.get("peripherals.DripPresence") is True
        and status.get("peripherals.WaterTankLow", False) is False
        and status.get("accessories.None") is True
        and all(status.get(f"peripherals.{key}", False) is False for key in _ACCESSORY_PERIPHERALS)
        and all(status.get(f"alarms.{key}") is False for key in _REQUIRED_ALARMS)
        and all(
            value is False
            for key, value in status.items()
            if key.startswith(("alarms.", "accessories.")) and key != "accessories.None"
        )
    )


def supported_firmware(capabilities: dict[str, Any]) -> bool:
    return all(capabilities.get(field) == value for field, value in _FIRMWARE.items())


def pilot_connected(coordinator: DaedalusCoordinator) -> bool:
    cloud = (coordinator.data or {}).get("cloud") or {}
    return (
        pilot_enabled(coordinator.entry)
        and coordinator.lan_connection is not None
        and supported_firmware(cloud.get("capabilities_flat", {}))
    )


async def async_read_espresso_ready(coordinator: DaedalusCoordinator) -> tuple[dict[str, Any], int | float]:
    """Read current owner, firmware and readiness without sending an appliance command."""
    entry = coordinator.entry
    jwt = entry.data[CONF_JWT]
    session = coordinator.http_session
    try:
        async with asyncio.timeout(25):
            owner = await fetch_owned_device(session, serial=coordinator.serial_number, jwt=jwt)
            if (
                not _pilot_model(owner.get("machineModel"))
                or owner["machineName"] != coordinator.machine_name
                or _directory_presence(owner) not in (None, "ONLINE")
            ):
                raise HomeAssistantError("Brew requires the connected ECAM47080 in the owner account.")
            docs = await ShadowClient(session, thing_name=owner["machineName"], jwt=jwt).fetch()
    except (CloudTelemetryError, WarmupError, OSError, TimeoutError):
        raise HomeAssistantError("Could not verify machine readiness. No brew request was sent.") from None
    document = docs.get("MachineStatus", {})
    stamp = reported_field_timestamp(document, "Status")
    status = flatten_shadow({"state": {"reported": _reported(document)}})
    if not supported_firmware(_reported(docs.get("MachineCapabilities", {}))):
        raise HomeAssistantError("This machine's firmware is outside the Espresso pilot.")
    if stamp is None or not ready_for_espresso(status, stamp):
        raise HomeAssistantError("Brew requires a recent Idle report, clear alarms and the standard coffee spout.")
    return status, stamp


def espresso_request_id() -> str:
    """Use the app's five-character alphanumeric request ID."""
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(5))


def espresso_parameters() -> dict[str, Any]:
    """Return the single observed command, using its verified default quantities."""
    return {
        "AppId": "MCL",
        "RecipeId": 1,
        "BeverageId": 1,
        "ProfileId": 1,
        "Custom": False,
        "Save": False,
        "StopStep": 0,
        "StopBrew": False,
        "beverageParameters": {"Water": 40, "Aroma": 4},
    }
