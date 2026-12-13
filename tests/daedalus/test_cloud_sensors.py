"""Entity rendering for mapped vs unknown cloud shadow keys (issue #18).

Uses the stubbed homeassistant bases from the root conftest — no HA runtime.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.helpers.entity import EntityCategory

from custom_components.delonghi_daedalus import binary_sensor as bs
from custom_components.delonghi_daedalus import sensor as sp
from custom_components.delonghi_daedalus.cloud import _directory_machines
from custom_components.delonghi_daedalus.cloud_keys import lookup_cloud_key
from custom_components.delonghi_daedalus.const import CONF_CLOUD_TELEMETRY, CONF_DRINK_VISIBILITY, DOMAIN
from custom_components.delonghi_daedalus.device import DaedalusDevice


class _FakeCoordinator:
    serial_number = "SN-TEST"

    def __init__(self, data: dict, **entry_data: str) -> None:
        self.entry = SimpleNamespace(data=entry_data)
        self.data = data
        self.device = DaedalusDevice(self)
        self.listeners: list[Callable[[], None]] = []

    def async_add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def update(self, data: dict) -> None:
        self.data = data
        for callback in list(self.listeners):
            callback()


def _cloud(**flats) -> dict:
    return {"cloud": {"machine_name": "thing-1", **flats}}


# ------------------------------------------------------------------ sensor --


def test_known_status_key_uses_translation() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"OperatingState": "Standby"}))
    entity = sp.DaedalusCloudSensor(coord, "status_flat", "OperatingState", meta=lookup_cloud_key("OperatingState"))
    assert entity._attr_translation_key == "cloud_operating_state"
    assert getattr(entity, "_attr_name", None) is None
    assert entity._attr_unique_id == "SN-TEST_cloud_OperatingState"
    assert entity.native_value == "Standby"
    assert getattr(entity, "_attr_entity_category", None) is None
    assert entity.extra_state_attributes == {"shadow_key": "OperatingState"}


def test_unknown_key_keeps_raw_fallback() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"opaque.field": 7}))
    entity = sp.DaedalusCloudSensor(coord, "status_flat", "opaque.field", meta=None)
    assert entity._attr_name == "Cloud opaque field"
    assert getattr(entity, "_attr_translation_key", None) is None
    assert entity.native_value == 7


def test_unmapped_bool_stringified() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"OpaqueFlag": True}))
    entity = sp.DaedalusCloudSensor(coord, "status_flat", "OpaqueFlag", meta=None)
    assert entity.native_value == "true"


def test_capability_diagnostic_own_namespace() -> None:
    coord = _FakeCoordinator(_cloud(capabilities_flat={"Languages": 27}))
    entity = sp.DaedalusCloudSensor(coord, "capabilities_flat", "Languages", meta=lookup_cloud_key("Languages"))
    assert entity._attr_unique_id == "SN-TEST_cloudcap_Languages"
    assert entity._attr_entity_category == EntityCategory.DIAGNOSTIC
    assert entity.native_value == 27


def test_oversized_languages_uses_count_and_list_attribute() -> None:
    languages = [f"LANGUAGE_{index:02}" for index in range(27)]
    value = json.dumps(languages)
    coord = _FakeCoordinator(_cloud(capabilities_flat={"Languages": value}))
    entity = sp.DaedalusCloudSensor(coord, "capabilities_flat", "Languages")
    assert entity.native_value == len(languages)
    assert entity.extra_state_attributes == {
        "shadow_key": "Languages",
        "languages": languages,
    }

    compact_value = json.dumps(languages[:2])
    coord.data = _cloud(capabilities_flat={"Languages": compact_value})
    assert entity.native_value == compact_value
    assert "languages" not in entity.extra_state_attributes


@pytest.mark.parametrize("key", ["opaque", "Languages"])
def test_state_length_boundary_preserves_short_string_and_omits_oversized_raw_value(key: str) -> None:
    value = "x" * 255
    coord = _FakeCoordinator(_cloud(capabilities_flat={key: value}))
    entity = sp.DaedalusCloudSensor(coord, "capabilities_flat", key)
    assert entity.native_value == value
    assert entity.extra_state_attributes == {"shadow_key": key}

    coord.data = _cloud(capabilities_flat={key: value + "x"})
    assert entity.native_value is None
    assert entity.extra_state_attributes == {"shadow_key": key, "value_length": 256}


@pytest.mark.parametrize("key, payload", [("opaque", ["x" * 256]), ("Languages", [{"token": "x" * 256}])])
def test_oversized_json_does_not_expose_unknown_or_structured_values(key: str, payload: list) -> None:
    value = json.dumps(payload)
    coord = _FakeCoordinator(_cloud(capabilities_flat={key: value}))
    entity = sp.DaedalusCloudSensor(coord, "capabilities_flat", key)
    assert entity.native_value is None
    assert entity.extra_state_attributes == {
        "shadow_key": key,
        "value_length": len(value),
    }


# ---------------------------------------------------------- binary_sensor --


def test_alarm_maps_to_problem_binary_sensor() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"Descale": True}))
    entity = bs.DaedalusCloudBinarySensor(coord, "status_flat", "Descale", lookup_cloud_key("Descale"))
    assert entity.is_on is True
    assert entity._attr_device_class == BinarySensorDeviceClass.PROBLEM
    assert entity._attr_translation_key == "cloud_descale"
    assert entity._attr_unique_id == "SN-TEST_cloud_Descale"
    assert entity.extra_state_attributes == {"shadow_key": "Descale"}
    assert getattr(entity, "_attr_entity_category", None) is None


def test_peripheral_bool_is_diagnostic() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"Jug": "Ano"}))
    entity = bs.DaedalusCloudBinarySensor(coord, "status_flat", "Jug", lookup_cloud_key("Jug"))
    assert entity.is_on is True
    assert getattr(entity, "_attr_device_class", None) is None
    assert entity._attr_entity_category == EntityCategory.DIAGNOSTIC


def test_unparsable_bool_is_unknown() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"Descale": "garbage"}))
    entity = bs.DaedalusCloudBinarySensor(coord, "status_flat", "Descale", lookup_cloud_key("Descale"))
    assert entity.is_on is None


# ------------------------------------------------------------- entry setup --


def _entry(cloud_telemetry: bool = True) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "ENTRY"
    entry.data = {CONF_CLOUD_TELEMETRY: cloud_telemetry}
    return entry


def _hass(coord: _FakeCoordinator) -> MagicMock:
    hass = MagicMock()
    hass.data = {DOMAIN: {"ENTRY": coord}}
    return hass


_CLOUD = _cloud(status_flat={"OperatingState": "Standby", "Descale": True, "opaque": 1})


def test_sensor_setup_skips_binary_keys() -> None:
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    cloud_entities = [e for e in added if isinstance(e, sp.DaedalusCloudSensor)]
    assert {e._key for e in cloud_entities} == {"OperatingState", "opaque"}
    assert len(coord.listeners) == 1


def test_binary_setup_adds_only_mapped_bools() -> None:
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    asyncio.run(bs.async_setup_entry(_hass(coord), _entry(), added.extend))
    cloud_entities = [e for e in added if isinstance(e, bs.DaedalusCloudBinarySensor)]
    assert [e._key for e in cloud_entities] == ["Descale"]
    assert len(coord.listeners) == 1


def test_setup_without_cloud_flag() -> None:
    coord = _FakeCoordinator(_CLOUD)
    sensors: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(cloud_telemetry=False), sensors.extend))
    assert all(not isinstance(e, sp.DaedalusCloudSensor) for e in sensors)
    assert not coord.listeners


def test_sensor_setup_registers_listener_when_shadows_absent() -> None:
    coord = _FakeCoordinator({"connected": True})  # no cloud key yet
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    assert len(coord.listeners) == 1
    assert not any(isinstance(e, sp.DaedalusCloudSensor) for e in added)


def test_device_info_on_all_platforms_without_changing_existing_entity_registry_keys() -> None:
    coord = _FakeCoordinator(
        _cloud(
            status_flat={"OperatingState": "Standby", "Descale": True, "opaque": 1, "peripherals.DripPresence": False},
            capabilities_flat={"Languages": 27},
        ),
        model="ECAM63070",
        machine_name="PRIVATE-THING",
    )
    added: list = []
    for platform in (sp, bs):
        asyncio.run(platform.async_setup_entry(_hass(coord), _entry(), added.extend))

    # HA finds an existing registry entry by platform/domain/unique ID before
    # attaching the device or applying defaults for any new registry entries.
    entities = {entity._attr_unique_id.removeprefix("SN-TEST_"): entity for entity in added}
    assert set(entities) == {
        "connection_id",
        "serial_number",
        "lan_ip",
        "connected",
        "cloud_OperatingState",
        "cloud_Descale",
        "cloud_opaque",
        "cloudcap_Languages",
        "cloud_peripherals.DripPresence",
    }
    device = entities["connected"]._attr_device_info
    assert all(entity._attr_device_info == device for entity in added)
    assert device["model"] == "PrimaDonna Aromatic ECAM630.70"
    assert device["manufacturer"] == "De'Longhi"
    assert "PRIVATE-THING" not in str(device)
    assert "SN-TEST" not in str(device)
    assert "connections" not in device
    assert all(domain == DOMAIN and len(identifier) == 64 for domain, identifier in device["identifiers"])
    assert len(device["identifiers"]) == 1

    legacy_device = bs.DaedalusConnectedSensor(_FakeCoordinator({}))._attr_device_info
    assert device["identifiers"] == legacy_device["identifiers"]
    assert legacy_device["name"] == "De'Longhi My Coffee Lounge"
    another = _FakeCoordinator({})
    another.serial_number = "SN-DIFFERENT"
    another.device = DaedalusDevice(another)
    assert bs.DaedalusConnectedSensor(another)._attr_device_info["identifiers"] != device["identifiers"]

    assert {
        key for key, entity in entities.items() if not getattr(entity, "_attr_entity_registry_enabled_default", True)
    } == {
        "connection_id",
        "serial_number",
        "lan_ip",
        "cloud_opaque",
        "cloudcap_Languages",
    }
    assert getattr(entities["cloud_peripherals.DripPresence"], "_attr_entity_category", None) is None
    assert entities["cloud_opaque"]._attr_entity_category == EntityCategory.DIAGNOSTIC


def test_cloud_availability_is_independent_of_the_lan_and_each_shadow() -> None:
    coord = _FakeCoordinator(
        {"connected": False, **_cloud(status_flat={"Descale": False}, capabilities_flat={"Languages": 27})}
    )
    lan = bs.DaedalusConnectedSensor(coord)
    session_id = sp.DaedalusConnectionIdSensor(coord)
    status = bs.DaedalusCloudBinarySensor(coord, "status_flat", "Descale", lookup_cloud_key("Descale"))
    capabilities = sp.DaedalusCloudSensor(coord, "capabilities_flat", "Languages")
    assert lan.available and not lan.is_on
    assert not session_id.available
    assert status.available and status.is_on is False
    assert capabilities.available

    coord.data = _cloud(status_flat={"Descale": False})
    assert status.available
    assert not capabilities.available

    coord.data = {"connected": True, "connection_id": 0}
    assert lan.available and lan.is_on
    assert session_id.available and session_id.native_value == 0
    assert not status.available


@pytest.mark.parametrize("capabilities_at_setup", [False, True])
def test_platforms_discover_staggered_shadows_and_late_keys(capabilities_at_setup: bool) -> None:
    capabilities = {"Languages": 27, "Jug": True}
    status = {"OperatingState": "Standby", "Descale": True}
    first = _cloud(capabilities_flat=capabilities)
    coord = _FakeCoordinator(first if capabilities_at_setup else {"connected": True})
    entries = [_entry(), _entry()]
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), entries[0], added.extend))
    asyncio.run(bs.async_setup_entry(_hass(coord), entries[1], added.extend))

    def cloud_ids(entities):
        return [
            e._attr_unique_id for e in entities if isinstance(e, (sp.DaedalusCloudSensor, bs.DaedalusCloudBinarySensor))
        ]

    capabilities_ids = ["SN-TEST_cloudcap_Languages", "SN-TEST_cloudcap_Jug"]
    assert cloud_ids(added) == (capabilities_ids if capabilities_at_setup else [])
    assert len(coord.listeners) == 2

    coord.update(first)
    assert cloud_ids(added) == capabilities_ids
    second = _cloud(status_flat=status)
    coord.update(second)
    coord.update(second)  # LAN refresh reusing the cloud snapshot
    coord.update(_cloud(status_flat=dict(status)))  # separate fetch with the same keys
    status_ids = ["SN-TEST_cloud_OperatingState", "SN-TEST_cloud_Descale"]
    assert cloud_ids(added) == capabilities_ids + status_ids

    # Both sources have supplied keys. A later snapshot can still introduce
    # new fields in them, and previously seen keys retain their IDs.
    latest_status = {**status, "CurrMode": 3, "alarms.Waste": True}
    latest = _cloud(status_flat=latest_status, capabilities_flat=capabilities)
    coord.update(latest)
    late_ids = ["SN-TEST_cloud_CurrMode", "SN-TEST_cloud_alarms.Waste"]
    assert cloud_ids(added) == capabilities_ids + status_ids + late_ids

    for entry in entries:
        entry.async_on_unload.call_args.args[0]()
    assert not coord.listeners
    coord.update(_cloud(status_flat={**latest_status, "opaque": 1}))
    assert cloud_ids(added) == capabilities_ids + status_ids + late_ids

    coord.update(latest)
    reloaded: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), reloaded.extend))
    asyncio.run(bs.async_setup_entry(_hass(coord), _entry(), reloaded.extend))
    assert len(coord.listeners) == 2
    assert sorted(cloud_ids(reloaded)) == sorted(cloud_ids(added))


def test_maintenance_counters_discovered_once_per_load_when_reported() -> None:
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    entry = _entry()
    asyncio.run(sp.async_setup_entry(_hass(coord), entry, added.extend))

    def counters(entities):
        return {e._attr_translation_key: e for e in entities if isinstance(e, sp.DaedalusMaintenanceCounterSensor)}

    assert not counters(added)
    coord.update(_cloud(maintenance_counters={"descale_count": 0}))
    descale = counters(added)["descale_count"]
    assert descale.native_value == 0
    assert descale.available

    totals = {"descale_count": 1, "water_filter_registration_count": 0}
    for _ in range(2):
        coord.update(_cloud(maintenance_counters=totals))
    assert sum(isinstance(e, sp.DaedalusMaintenanceCounterSensor) for e in added) == 2
    for key, entity in counters(added).items():
        assert entity._attr_unique_id == f"SN-TEST_{key}"
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity.native_value == totals[key]
        assert entity.available

    coord.update(_cloud(maintenance_counters={"descale_count": 1}))
    assert not counters(added)["water_filter_registration_count"].available
    coord.update({})
    assert all(not entity.available for entity in counters(added).values())
    entry.async_on_unload.call_args.args[0]()
    assert not coord.listeners

    coord.update(_cloud(maintenance_counters=totals))
    reloaded: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), reloaded.extend))
    assert [entity._attr_unique_id for entity in counters(reloaded).values()] == [
        entity._attr_unique_id for entity in counters(added).values()
    ]


def test_machine_settings_discovery_availability_and_metadata() -> None:
    coord = _FakeCoordinator(_cloud(status_flat={"Alarms.Filter": True}))
    added: list = []
    hass = _hass(coord)
    asyncio.run(sp.async_setup_entry(hass, _entry(), added.extend))
    asyncio.run(bs.async_setup_entry(hass, _entry(), added.extend))
    assert {entity._attr_translation_key for entity in added}.isdisjoint(
        {"descale_progress", "water_filter_usage", "grounds_container_fill", "auto_off_delay", "water_filter_installed"}
    )

    settings = {
        "descale_progress": 72,
        "water_filter_usage": 83,
        "grounds_container_fill": 0,
        "auto_off_delay": 30,
        "water_filter_installed": True,
    }
    for _ in range(2):
        coord.update(_cloud(status_flat={"Alarms.Filter": True}, machine_settings=settings))
    assert sum(entity._attr_translation_key in settings for entity in added) == len(settings)
    measurements = {
        entity._attr_translation_key: entity
        for entity in added
        if isinstance(entity, sp.DaedalusMaintenanceProgressSensor)
    }
    assert set(measurements) == {"descale_progress", "water_filter_usage", "grounds_container_fill"}
    for key, entity in measurements.items():
        assert entity._attr_unique_id == f"SN-TEST_{key}"
        assert entity._attr_native_unit_of_measurement == PERCENTAGE
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == settings[key]
        assert entity.available

    delay = next(entity for entity in added if isinstance(entity, sp.DaedalusAutoOffDelaySensor))
    assert delay._attr_unique_id == "SN-TEST_auto_off_delay"
    assert delay._attr_device_class == SensorDeviceClass.DURATION
    assert delay._attr_native_unit_of_measurement == UnitOfTime.MINUTES
    assert delay.native_value == 30
    assert delay.available

    installed = next(entity for entity in added if isinstance(entity, bs.DaedalusWaterFilterInstalledSensor))
    replacement = next(entity for entity in added if entity._attr_translation_key == "cloud_water_filter")
    assert installed._attr_unique_id == "SN-TEST_water_filter_installed"
    assert installed._attr_unique_id != replacement._attr_unique_id
    assert replacement._attr_device_class == BinarySensorDeviceClass.PROBLEM
    assert installed.available and installed.is_on is True

    coord.update(_cloud(machine_settings={"descale_progress": 0, "water_filter_installed": False}))
    assert measurements["descale_progress"].native_value == 0
    assert measurements["descale_progress"].available
    assert not measurements["water_filter_usage"].available
    assert not delay.available
    assert installed.available and installed.is_on is False
    coord.update({})
    assert not installed.available
    assert all(not entity.available for entity in measurements.values())


def test_reported_settings_and_raw_counts_are_available_only_when_reported():
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    hass = _hass(coord)
    asyncio.run(sp.async_setup_entry(hass, _entry(), added.extend))
    asyncio.run(bs.async_setup_entry(hass, _entry(), added.extend))
    types = (sp.DaedalusReportedMachineValueSensor, bs.DaedalusReportedUserSettingSensor)
    assert not any(isinstance(entity, types) for entity in added)

    settings = {
        "coffee_temperature_code": 0,
        "grounds_count_raw": 0,
        "water_total_raw": 42000,
        "beep_enabled": False,
        "energy_saving_enabled": True,
    }
    for _ in range(2):
        coord.update(_cloud(machine_settings=settings))
    reported = [entity for entity in added if isinstance(entity, types)]
    assert len(reported) == len(settings)
    for entity in reported:
        assert entity.available
        assert entity._attr_entity_category == EntityCategory.DIAGNOSTIC
        if isinstance(entity, sp.DaedalusReportedMachineValueSensor):
            assert getattr(entity, "_attr_native_unit_of_measurement", None) is None
            assert getattr(entity, "_attr_state_class", None) is None
            assert entity.native_value == settings[entity._attr_translation_key]
        else:
            assert entity.is_on is settings[entity._attr_translation_key]

    coord.update(_CLOUD)
    assert all(not entity.available for entity in reported)


def test_brewing_counters_discovered_when_optional_statistics_arrive() -> None:
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))

    def counters():
        return {e._attr_translation_key: e for e in added if isinstance(e, sp.DaedalusBrewingStatisticSensor)}

    assert counters() == {}
    coord.update(_cloud(brewing_statistics={"stopped_brew_count": 0}))
    assert counters()["stopped_brew_count"].native_value == 0
    totals = {"brew_count": 12, "stopped_brew_count": 1, "brewing_error_count": 0}
    coord.update(_cloud(brewing_statistics=totals))
    coord.update(_cloud(brewing_statistics=totals))
    assert sum(isinstance(e, sp.DaedalusBrewingStatisticSensor) for e in added) == 3
    for key, value in totals.items():
        entity = counters()[key]
        assert entity._attr_unique_id == f"SN-TEST_{key}"
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity.native_value == value
        assert entity.available

    coord.update(_cloud(brewing_statistics={}))
    assert all(not entity.available for entity in counters().values())
    coord.update(_cloud(brewing_statistics=totals))
    assert all(entity.available for entity in counters().values())
    assert sum(isinstance(e, sp.DaedalusBrewingStatisticSensor) for e in added) == 3


def test_drink_counters_are_discovered_only_on_report_and_remain_registered() -> None:
    coord = _FakeCoordinator(_CLOUD, model="ECAM47075")
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))

    def drink_counters():
        return {
            entity.suggested_object_id: entity
            for entity in added
            if isinstance(entity, (sp.DaedalusRecipeBrewCountSensor, sp.DaedalusClusterBrewCountSensor))
        }

    assert drink_counters() == {}
    coord.update(_cloud(recipe_brew_counts={42: 0}, cluster_brew_counts={"hot_brew_count": 0}))
    assert set(drink_counters()) == {"recipe_42_brew_count", "hot_brew_count"}
    for entity in drink_counters().values():
        assert entity.available
        assert entity.native_value == 0
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity._attr_unique_id == f"SN-TEST_{entity.suggested_object_id}"
    recipe = drink_counters()["recipe_42_brew_count"]
    assert recipe._attr_entity_registry_enabled_default is False
    assert recipe._attr_extra_state_attributes == {"recipe_id": 42}
    assert recipe._attr_icon == "mdi:coffee-outline"
    assert drink_counters()["hot_brew_count"]._attr_icon == "mdi:coffee"
    assert getattr(drink_counters()["hot_brew_count"], "_attr_entity_registry_enabled_default", True)

    report = _cloud(recipe_brew_counts={7: 1}, cluster_brew_counts={"cold_brew_count": 0})
    coord.update(report)
    coord.update(report)
    assert len([entity for entity in added if isinstance(entity, type(recipe))]) == 2
    assert len(drink_counters()) == 4
    assert recipe.native_value is None
    assert not recipe.available
    assert not drink_counters()["hot_brew_count"].available
    assert drink_counters()["cold_brew_count"].available
    assert drink_counters()["cold_brew_count"]._attr_icon == "mdi:snowflake"

    coord.update({})
    assert all(not entity.available for entity in drink_counters().values())
    coord.update(_cloud(recipe_brew_counts={42: 2}, cluster_brew_counts={"hot_brew_count": 1}))
    assert drink_counters()["recipe_42_brew_count"] is recipe
    assert recipe.available and recipe.native_value == 2
    assert not drink_counters()["cold_brew_count"].available


def test_drink_counters_depend_on_cloud_telemetry() -> None:
    report = _cloud(recipe_brew_counts={42: 1}, cluster_brew_counts={"hot_brew_count": 1})
    coord = _FakeCoordinator(report)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(cloud_telemetry=False), added.extend))
    coord.update(report)
    assert not any(isinstance(e, (sp.DaedalusRecipeBrewCountSensor, sp.DaedalusClusterBrewCountSensor)) for e in added)


@pytest.mark.parametrize(
    ("model", "capabilities", "named"),
    [
        ("ECAM47075", {}, True),
        ("ECAM47070", {"MachineModelUI": "206.3"}, True),
        (None, {"MachineModelUI": "ecam470.70"}, True),
        ("ECAM470.70.B", {}, False),
        ("ECAM47071", {}, False),
        (" ecam470.75.txb ", {}, True),
        (None, {"MachineModelUi": "ECAM470.75TXB"}, True),
        (None, {"MachineModelUI": "ECAM470.75TXB"}, True),
        (None, {"MachineModelUi": "ECAM470.75TXB", "MachineModelUI": "ECAM63070"}, False),
        (None, {"MachineModelUI": "206.3"}, False),
        ("ECAM63070", {"MachineModelUI": "ECAM470.75.TXB"}, False),
        ("ECAM470.75.B", {}, False),
        ("ECAM47076", {}, False),
        ("Eletta Ultra", {"MachineModelUI": "ECAM470.75.TXB"}, False),
        (None, {}, False),
    ],
)
def test_recipe_mapping_uses_verified_model_without_changing_entity_identity(model, capabilities, named):
    cloud = _cloud(recipe_brew_counts={7: 8}, capabilities_flat=capabilities)
    coord = _FakeCoordinator(cloud, model=model)
    recipe = sp.DaedalusRecipeBrewCountSensor(coord, recipe_id=7)
    assert recipe._attr_translation_key == ("recipe_cappuccino_brew_count" if named else "recipe_brew_count")
    assert recipe._attr_unique_id == "SN-TEST_recipe_7_brew_count"
    assert recipe.suggested_object_id == "recipe_7_brew_count"
    assert recipe.native_value == 8

    other = _FakeCoordinator(cloud, model=model)
    other.serial_number = "SN-SECOND"
    other_recipe = sp.DaedalusRecipeBrewCountSensor(other, recipe_id=7)
    assert other_recipe._attr_unique_id == "SN-SECOND_recipe_7_brew_count"


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM470.75.TXB", "recipe_mild_filter_brew_count"),
        ("ECAM47070", "recipe_mild_filter_brew_count"),
        ("ECAM470.75.B", "recipe_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
    ],
)
def test_recipe_32_name_is_model_scoped_and_identity_is_numeric(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={32: 0}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_32_brew_count"
    assert recipe.suggested_object_id == "recipe_32_brew_count"
    assert recipe.native_value == 0

    coord.update(_cloud(recipe_brew_counts={32: 1}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [recipe]
    assert recipe.native_value == 1


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM47070", "recipe_filter_coffee_brew_count"),
        ("ECAM470.75.TXB", "recipe_filter_coffee_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
    ],
)
def test_recipe_3_filter_coffee_name_is_model_scoped(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={3: 0}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_3_brew_count"
    assert recipe.suggested_object_id == "recipe_3_brew_count"
    assert recipe.native_value == 0

    coord.update(_cloud(recipe_brew_counts={3: 1}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [recipe]
    assert recipe.native_value == 1


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM47070", "recipe_flat_white_brew_count"),
        ("ECAM470.70", "recipe_flat_white_brew_count"),
        ("ECAM47075", "recipe_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
        (None, "recipe_brew_count"),
    ],
)
def test_recipe_10_flat_white_is_scoped_and_keeps_identity(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={10: 0}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_10_brew_count"
    assert recipe.suggested_object_id == "recipe_10_brew_count"
    assert recipe.native_value == 0
    coord.update(_cloud(recipe_brew_counts={10: 1}))
    assert recipe.native_value == 1


@pytest.mark.parametrize(
    ("translation_file", "expected"),
    [
        ("strings.json", "Flat White brew count"),
        ("translations/en.json", "Flat White brew count"),
        ("translations/fr.json", "Nombre de préparations de Flat White"),
        ("translations/ro.json", "Număr de preparări de Flat White"),
    ],
)
def test_recipe_10_flat_white_translation(translation_file, expected):
    translations = json.loads((Path(sp.__file__).parent / translation_file).read_text(encoding="utf-8"))
    assert translations["entity"]["sensor"]["recipe_flat_white_brew_count"]["name"] == expected


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM47070", "recipe_iced_cappuccino_brew_count"),
        ("ECAM470.70", "recipe_iced_cappuccino_brew_count"),
        ("ECAM47075", "recipe_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
        (None, "recipe_brew_count"),
    ],
)
def test_recipe_51_iced_cappuccino_is_scoped_and_keeps_identity(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={51: 2}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]
    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_51_brew_count"
    assert recipe.suggested_object_id == "recipe_51_brew_count"
    assert recipe.native_value == 2
    coord.update(_cloud(recipe_brew_counts={51: 3}))
    assert recipe.native_value == 3


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM47070", "recipe_caffelatte_brew_count"),
        ("ECAM470.70", "recipe_caffelatte_brew_count"),
        ("ECAM47075", "recipe_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
        (None, "recipe_brew_count"),
    ],
)
def test_recipe_9_caffelatte_is_scoped_and_keeps_identity(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={9: 0}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]
    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_9_brew_count"
    assert recipe.suggested_object_id == "recipe_9_brew_count"
    assert recipe.native_value == 0
    coord.update(_cloud(recipe_brew_counts={9: 1}))
    assert recipe.native_value == 1


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM47070", "recipe_cold_brew_latte_brew_count"),
        ("ECAM470.70", "recipe_cold_brew_latte_brew_count"),
        ("ECAM47075", "recipe_brew_count"),
        ("ECAM63070", "recipe_brew_count"),
        (None, "recipe_brew_count"),
    ],
)
def test_recipe_123_cold_brew_latte_is_scoped_and_keeps_identity(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={123: 0}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]
    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_123_brew_count"
    assert recipe.suggested_object_id == "recipe_123_brew_count"
    assert recipe.native_value == 0
    coord.update(_cloud(recipe_brew_counts={123: 1}))
    assert recipe.native_value == 1


@pytest.mark.parametrize(
    ("translation_file", "expected"),
    [
        ("strings.json", "Iced Cappuccino brew count"),
        ("translations/en.json", "Iced Cappuccino brew count"),
        ("translations/fr.json", "Nombre de cappuccinos glacés"),
        ("translations/ro.json", "Număr de preparări de cappuccino cu gheață"),
    ],
)
def test_recipe_51_iced_cappuccino_translation(translation_file, expected):
    translations = json.loads((Path(sp.__file__).parent / translation_file).read_text(encoding="utf-8"))
    assert translations["entity"]["sensor"]["recipe_iced_cappuccino_brew_count"]["name"] == expected


@pytest.mark.parametrize(
    ("model", "named"),
    [
        ("ECAM47070", True),
        ("ECAM470.70", True),
        ("ECAM47075", False),
        ("ECAM470.75.TXB", False),
        ("ECAM47080", False),
        ("ECAM63070", False),
        (None, False),
    ],
)
def test_tea_and_iced_flat_white_labels_are_scoped_and_keep_identity(model, named):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={22: 0, 54: 1}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    tea, iced_flat_white = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    for entity, recipe_id, drink, initial in ((tea, 22, "tea", 0), (iced_flat_white, 54, "iced_flat_white", 1)):
        object_id = f"recipe_{recipe_id}_brew_count"
        assert entity.suggested_object_id == object_id
        assert entity._attr_unique_id == f"SN-TEST_{object_id}"
        assert entity._attr_translation_key == (f"recipe_{drink}_brew_count" if named else "recipe_brew_count")
        assert entity.native_value == initial

    coord.update(_cloud(recipe_brew_counts={22: 1, 54: 2}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [
        tea,
        iced_flat_white,
    ]
    assert (tea.native_value, iced_flat_white.native_value) == (1, 2)


@pytest.mark.parametrize(
    ("model", "named"),
    [
        ("ECAM47070", True),
        ("ECAM470.70", True),
        ("ECAM63070", True),
        ("ECAM47075", False),
        ("ECAM47080", False),
        (None, False),
    ],
)
def test_recipe_15_cappuccino_mix_label_is_scoped_and_keeps_identity(model, named):
    # Issue #133: one Cappuccino Mix moved the total (166 to 167), the hot brew
    # count (150 to 151) and recipe 15 alone (5 to 6) on ECAM47070.
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={15: 5}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (cappuccino_mix,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert cappuccino_mix.suggested_object_id == "recipe_15_brew_count"
    assert cappuccino_mix._attr_unique_id == "SN-TEST_recipe_15_brew_count"
    assert cappuccino_mix._attr_translation_key == (
        "recipe_cappuccino_mix_brew_count" if named else "recipe_brew_count"
    )
    assert cappuccino_mix.native_value == 5

    coord.update(_cloud(recipe_brew_counts={15: 6}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [cappuccino_mix]
    assert cappuccino_mix.native_value == 6


@pytest.mark.parametrize(
    ("translation_file", "tea", "iced_flat_white"),
    [
        ("strings.json", "Tea brew count", "Iced Flat White brew count"),
        ("translations/en.json", "Tea brew count", "Iced Flat White brew count"),
        ("translations/fr.json", "Nombre de préparations de thé", "Nombre de préparations de Flat White glacé"),
        ("translations/ro.json", "Număr de preparări de ceai", "Număr de preparări de Flat White cu gheață"),
    ],
)
def test_tea_and_iced_flat_white_translations(translation_file, tea, iced_flat_white):
    translations = json.loads((Path(sp.__file__).parent / translation_file).read_text(encoding="utf-8"))
    sensors = translations["entity"]["sensor"]
    assert sensors["recipe_tea_brew_count"]["name"] == tea
    assert sensors["recipe_iced_flat_white_brew_count"]["name"] == iced_flat_white


def test_recipe_6_americano_name_on_eletta_ultra():
    # Verified on an Eletta Ultra ECAM47070 by the reporter of #99: one Americano
    # on Daedalus v0.5.2 moved the total (90 to 91) and recipe 6 alone (2 to 3).
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={6: 2}), model="ECAM47070")
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert recipe._attr_translation_key == "recipe_americano_brew_count"
    assert recipe._attr_unique_id == "SN-TEST_recipe_6_brew_count"
    assert recipe.suggested_object_id == "recipe_6_brew_count"
    assert recipe.native_value == 2

    coord.update(_cloud(recipe_brew_counts={6: 3}))
    assert recipe.native_value == 3


@pytest.mark.parametrize("directory_code", ["ECAM470.75.TXB", "ECAM47075", "ECAM47075TXB", "ECAM47070", "ECAM470.70"])
def test_verified_directory_product_codes_reach_recipe_names(directory_code):
    (machine,) = _directory_machines([{"serialNumber": "SN-TEST", "machineModel": directory_code}])
    assert machine.model == directory_code
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={7: 1}), model=machine.model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]
    assert recipe._attr_translation_key == "recipe_cappuccino_brew_count"
    assert recipe._attr_unique_id == "SN-TEST_recipe_7_brew_count"
    assert recipe.suggested_object_id == "recipe_7_brew_count"
    assert recipe.native_value == 1

    coord.update(_cloud(recipe_brew_counts={7: 2}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [recipe]
    assert recipe.native_value == 2


def test_recipe_limit_keeps_existing_registry_entries_and_high_ids(monkeypatch):
    monkeypatch.setattr(sp, "_MAX_RECIPE_SENSORS", 2)
    records = [
        SimpleNamespace(
            unique_id="SN-TEST_recipe_123_brew_count",
            domain="sensor",
            platform=DOMAIN,
            entity_id="sensor.user_renamed_recipe",
            disabled_by="user",
        ),
        SimpleNamespace(unique_id="OTHER_recipe_0_brew_count", domain="sensor", platform=DOMAIN),
    ]
    monkeypatch.setattr(
        sp,
        "entity_registry",
        SimpleNamespace(async_get=lambda _hass: None, async_entries_for_config_entry=lambda *_: records),
    )
    high_id = 4294967295
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={high_id: 2}))
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))

    def recipe_ids(entities):
        return [
            entity._attr_extra_state_attributes["recipe_id"]
            for entity in entities
            if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)
        ]

    assert recipe_ids(added) == [high_id]
    coord.update(_cloud(recipe_brew_counts={123: 1, 42: 1, 43: 1}))
    assert recipe_ids(added) == [high_id, 123]

    records.append(SimpleNamespace(unique_id=f"SN-TEST_recipe_{high_id}_brew_count", domain="sensor", platform=DOMAIN))
    reloaded = _FakeCoordinator(_cloud(recipe_brew_counts={high_id: 3, 123: 2, 14: 1}))
    reloaded_entities: list = []
    asyncio.run(sp.async_setup_entry(_hass(reloaded), _entry(), reloaded_entities.extend))
    assert recipe_ids(reloaded_entities) == [123, high_id]


@pytest.mark.parametrize(
    ("translation_file", "generic_name", "cold_name", "mild_filter_name"),
    [
        ("strings.json", "Recipe 42 brew count", "Cold brew count", "Mild Filter brew count"),
        ("translations/en.json", "Recipe 42 brew count", "Cold brew count", "Mild Filter brew count"),
        (
            "translations/fr.json",
            "Nombre de préparations de la recette 42",
            "Nombre de préparations froides",
            "Nombre de préparations de Mild Filter",
        ),
        (
            "translations/ro.json",
            "Număr de preparări pentru rețeta 42",
            "Număr de preparări reci",
            "Număr de preparări de Mild Filter",
        ),
    ],
)
def test_drink_counter_translations(translation_file, generic_name, cold_name, mild_filter_name):
    translations = json.loads((Path(sp.__file__).parent / translation_file).read_text(encoding="utf-8"))
    names = translations["entity"]["sensor"]
    coord = _FakeCoordinator(_CLOUD, model="ECAM47075")
    generic = sp.DaedalusRecipeBrewCountSensor(coord, recipe_id=42)
    assert names[generic._attr_translation_key]["name"].format(**generic._attr_translation_placeholders) == generic_name
    assert names["hot_brew_count"]["name"]
    assert names["cold_brew_count"]["name"] == cold_name
    assert names["recipe_mild_filter_brew_count"]["name"] == mild_filter_name
    for recipe_id, translation_key in {
        7: "recipe_cappuccino_brew_count",
        8: "recipe_latte_macchiato_brew_count",
        29: "recipe_cafe_con_leche_brew_count",
        32: "recipe_mild_filter_brew_count",
        33: "recipe_caffe_crema_brew_count",
        35: "recipe_black_eye_brew_count",
        52: "recipe_iced_latte_macchiato_brew_count",
    }.items():
        named = sp.DaedalusRecipeBrewCountSensor(coord, recipe_id=recipe_id)
        assert named._attr_translation_key == translation_key
        assert names[translation_key]["name"].format()


def test_visible_drinks_sensor_appears_on_first_valid_report() -> None:
    coord = _FakeCoordinator(_CLOUD)
    entry = _entry()
    entry.data[CONF_DRINK_VISIBILITY] = True
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), entry, added.extend))
    assert not any(isinstance(entity, sp.DaedalusVisibleDrinksSensor) for entity in added)

    coord.update(_cloud(visible_drinks_count=0))
    coord.update(_cloud(visible_drinks_count=0))
    (sensor,) = [entity for entity in added if isinstance(entity, sp.DaedalusVisibleDrinksSensor)]
    assert sensor._attr_unique_id == "SN-TEST_visible_drinks_count"
    assert sensor.available
    assert sensor.native_value == 0
    coord.update(_cloud())
    assert not sensor.available


def test_time_buckets_are_an_opt_in_diagnostic_with_real_zero_attributes() -> None:
    coord = _FakeCoordinator(_CLOUD)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))

    coord.update(_cloud(brewing_statistics={"brew_count": 2}, brewing_hours={}))
    assert not any(isinstance(entity, sp.DaedalusBrewingHoursSensor) for entity in added)
    buckets = {"Time0_2": 0, "Time12_14": 2}
    coord.update(_cloud(brewing_hours=buckets))
    coord.update(_cloud(brewing_hours=buckets))
    (histogram,) = [entity for entity in added if isinstance(entity, sp.DaedalusBrewingHoursSensor)]
    assert histogram._attr_unique_id == "SN-TEST_brewing_hours"
    assert histogram._attr_entity_category == EntityCategory.DIAGNOSTIC
    assert histogram._attr_entity_registry_enabled_default is False
    assert histogram.native_value == 2
    assert histogram.available
    assert histogram.extra_state_attributes == buckets

    coord.update(_cloud(brewing_statistics={"brew_count": 3}, brewing_hours={}))
    assert histogram.native_value is None
    assert not histogram.available
    coord.update(_cloud(brewing_hours={"Time0_2": 0}))
    assert histogram.available
    assert histogram.extra_state_attributes == {"Time0_2": 0}


@pytest.mark.parametrize(
    ("model", "capabilities", "named"),
    [
        ("ECAM63070", {"MachineModelUI": "ECAM470.75.TXB"}, True),
        (" ecam630.70 ", {}, True),
        (None, {"MachineModelUi": "ECAM630.70"}, True),
        (None, {"MachineModelUI": "ECAM63070"}, True),
        (None, {"MachineModelUi": "ECAM630.70", "MachineModelUI": "ECAM63070"}, True),
        (None, {"MachineModelUi": "ECAM630.70", "MachineModelUI": "ECAM470.75.TXB"}, False),
        (None, {"MachineModelUI": "206.3"}, False),
        (None, {"OtherModelUI": "ECAM63070"}, False),
        ("206.3", {"MachineModelUI": "ECAM63070"}, False),
        ("PrimaDonna Aromatic ECAM630.70", {"MachineModelUI": "ECAM63070"}, False),
        ("ECAM470.75.TXB", {"MachineModelUI": "ECAM63070"}, False),
        ("ECAM630.70.TB", {}, False),
        ("ECAM630.75", {}, False),
        ("ECAM63050", {}, False),
        ("ECAM47080", {}, False),
    ],
)
def test_aromatic_recipe_labels_require_verified_product_code(model, capabilities, named):
    report = _cloud(recipe_brew_counts={1: 3, 15: 7, 31: 2, 42: 0}, capabilities_flat=capabilities)
    coord = _FakeCoordinator(report, model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    recipes = {
        entity._attr_extra_state_attributes["recipe_id"]: entity
        for entity in added
        if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)
    }

    assert recipes.keys() == {1, 15, 31, 42}
    for recipe_id, name_key in {
        1: "recipe_espresso_brew_count",
        15: "recipe_cappuccino_mix_brew_count",
        31: "recipe_galao_brew_count",
        42: None,
    }.items():
        recipe = recipes[recipe_id]
        assert recipe._attr_unique_id == f"SN-TEST_recipe_{recipe_id}_brew_count"
        assert recipe.suggested_object_id == f"recipe_{recipe_id}_brew_count"
        assert recipe._attr_entity_registry_enabled_default is (named and name_key is not None)
        if named and name_key is not None:
            assert recipe._attr_translation_key == name_key
            assert not getattr(recipe, "_attr_translation_placeholders", None)
        else:
            assert recipe._attr_translation_key == "recipe_brew_count"
            assert recipe._attr_translation_placeholders == {"recipe_id": str(recipe_id)}


@pytest.mark.parametrize(
    ("model", "translation_key"),
    [
        ("ECAM63070", "recipe_latte_macchiato_brew_count"),
        ("ECAM630.70", "recipe_latte_macchiato_brew_count"),
        ("ECAM470.75.TXB", "recipe_latte_macchiato_brew_count"),
        ("ECAM630.75", "recipe_brew_count"),
        ("206.3", "recipe_brew_count"),
    ],
)
def test_recipe_8_latte_macchiato_name_is_model_scoped(model, translation_key):
    coord = _FakeCoordinator(_cloud(recipe_brew_counts={8: 6}), model=model)
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (recipe,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert recipe._attr_translation_key == translation_key
    assert recipe._attr_unique_id == "SN-TEST_recipe_8_brew_count"
    assert recipe.suggested_object_id == "recipe_8_brew_count"
    assert recipe.native_value == 6

    coord.update(_cloud(recipe_brew_counts={8: 7}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [recipe]
    assert recipe.native_value == 7


@pytest.mark.parametrize(
    ("recipe_id", "translation_key"),
    [(15, "recipe_cappuccino_mix_brew_count"), (31, "recipe_galao_brew_count")],
)
def test_aromatic_label_keeps_earlier_recipe_registry_identity(monkeypatch, recipe_id, translation_key):
    generic = sp.DaedalusRecipeBrewCountSensor(_FakeCoordinator(_CLOUD), recipe_id=recipe_id)
    assert generic._attr_translation_key == "recipe_brew_count"
    record = SimpleNamespace(
        unique_id=generic._attr_unique_id,
        domain="sensor",
        platform=DOMAIN,
        entity_id="sensor.breakfast_preparations",
        name="Breakfast preparations",
        disabled_by="user",
    )
    registry = SimpleNamespace(async_get=lambda _hass: None, async_entries_for_config_entry=lambda *_: [record])
    monkeypatch.setattr(sp, "entity_registry", registry)
    monkeypatch.setattr(sp, "_MAX_RECIPE_SENSORS", 1)

    coord = _FakeCoordinator(_cloud(recipe_brew_counts={1: 8, recipe_id: 13}), model="ECAM63070")
    added: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), added.extend))
    (named,) = [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)]

    assert named._attr_translation_key == translation_key
    assert named._attr_unique_id == record.unique_id
    assert named.suggested_object_id == generic.suggested_object_id
    assert named._attr_entity_registry_enabled_default is True
    assert generic._attr_entity_registry_enabled_default is False
    assert named._attr_state_class == generic._attr_state_class == SensorStateClass.TOTAL_INCREASING
    assert named.native_value == 13

    coord.update(_cloud(recipe_brew_counts={1: 8, recipe_id: 14}))
    assert [entity for entity in added if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [named]
    assert named.native_value == 14


@pytest.mark.parametrize("capabilities", [None, {"MachineModelUI": "ECAM63070"}])
def test_new_aromatic_recipe_candidates_wait_one_cloud_read_for_the_model(capabilities):
    coord = _FakeCoordinator(_cloud(fetched_at=100, recipe_brew_counts={1: 0, 42: 2}))
    entities: list = []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), entities.extend))
    assert [entity._value_key for entity in entities if isinstance(entity, sp.DaedalusRecipeBrewCountSensor)] == [42]

    next_read = _cloud(fetched_at=220, recipe_brew_counts={1: 0, 42: 2})
    if capabilities is not None:
        next_read["cloud"]["capabilities_flat"] = capabilities
    coord.update(next_read)
    (espresso,) = [
        entity for entity in entities if isinstance(entity, sp.DaedalusRecipeBrewCountSensor) and entity._value_key == 1
    ]
    assert espresso._attr_entity_registry_enabled_default is (capabilities is not None)
    assert espresso._attr_unique_id == "SN-TEST_recipe_1_brew_count"
    assert espresso.native_value == 0


def test_report_times_accessory_and_idle_discover_late_and_become_unavailable():
    coord = _FakeCoordinator({})
    sensors, binary = [], []
    asyncio.run(sp.async_setup_entry(_hass(coord), _entry(), sensors.extend))
    asyncio.run(bs.async_setup_entry(_hass(coord), _entry(), binary.extend))

    snapshot = _cloud(
        status_flat={"Status": "Idle", "accessories.IDFHot": True, "peripherals.HotJug": True},
        last_report=1763443000,
        status_read_at=1763443100,
        statistics_updated=1763443010,
        statistics_read_at=1763443130,
    )
    coord.update(snapshot)
    times = {
        entity._attr_translation_key: entity for entity in sensors if isinstance(entity, sp.DaedalusReportTimeSensor)
    }
    assert len(times) == 4
    assert times["last_report"].native_value == datetime.fromtimestamp(1763443000, UTC)
    assert times["status_read_at"].native_value > times["last_report"].native_value
    assert times["statistics_read_at"].native_value > times["statistics_updated"].native_value
    assert times["last_report"]._attr_entity_registry_enabled_default is True
    assert times["status_read_at"]._attr_entity_registry_enabled_default is False
    (accessory,) = [entity for entity in sensors if isinstance(entity, sp.DaedalusAccessorySensor)]
    (idle,) = [entity for entity in binary if isinstance(entity, bs.DaedalusIdleSensor)]
    assert accessory.native_value == "hot_carafe"
    assert idle.is_on is True

    coord.update(_cloud(status_flat={"Status": "Standby", "accessories.None": True, "accessories.Water": True}))
    assert not accessory.available
    assert idle.is_on is False
    assert not times["last_report"].available
    coord.update(_cloud(status_flat={"Status": 7, "accessories.None": True}))
    assert accessory.native_value == "none"
    assert not idle.available
    coord.update({})
    assert not accessory.available
    assert not idle.available
    assert all(not entity.available for entity in times.values())

    coord.update(snapshot)
    assert sum(isinstance(entity, sp.DaedalusReportTimeSensor) for entity in sensors) == 4
    assert sum(isinstance(entity, sp.DaedalusAccessorySensor) for entity in sensors) == 1
    assert sum(isinstance(entity, bs.DaedalusIdleSensor) for entity in binary) == 1


@pytest.mark.parametrize(
    ("translation_file", "espresso", "cappuccino_mix", "galao"),
    [
        ("strings.json", "Espresso brew count", "Cappuccino Mix brew count", "Galão brew count"),
        ("translations/en.json", "Espresso brew count", "Cappuccino Mix brew count", "Galão brew count"),
        (
            "translations/fr.json",
            "Nombre d’espressos",
            "Nombre de préparations de Cappuccino Mix",
            "Nombre de préparations de Galão",
        ),
        (
            "translations/ro.json",
            "Număr de preparări de espresso",
            "Număr de preparări de Cappuccino Mix",
            "Număr de preparări de Galão",
        ),
    ],
)
def test_aromatic_recipe_count_translations(translation_file, espresso, cappuccino_mix, galao):
    translations = json.loads((Path(sp.__file__).parent / translation_file).read_text(encoding="utf-8"))
    names = translations["entity"]["sensor"]
    coord = _FakeCoordinator(_CLOUD, model="ECAM63070")
    for recipe_id, expected in ((1, espresso), (15, cappuccino_mix), (31, galao)):
        recipe = sp.DaedalusRecipeBrewCountSensor(coord, recipe_id=recipe_id)
        assert names[recipe._attr_translation_key]["name"] == expected
