"""Sensor platform for De'Longhi Coffee."""

from __future__ import annotations

from binascii import crc_hqx
from datetime import UTC, datetime
from time import time
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import DeLonghiApi
from .const import BASELINE_MASK_ALERT_REFRESHES, BLOCKING_ALARM_BITS, DOMAIN
from .coordinator import DeLonghiCoordinator
from .local_baseline import LocalBaselineStore
from .logger import get_logger

_LOGGER = get_logger(__name__)

# Espresso actions observed on the Eletta Explore in issues #83 and #89.
# Progress is zero during early preparation and can reach 100 before the
# action clears. Action 4 (grinding) opens the cycle while the state byte
# still reads Ready, so leaving it out showed Ready for the first ~5 s of
# every brew (#89).
#
# That 4 is an *action*, not to be read as the state 4: MACHINE_STATES maps
# state code 4 to "Error", a different byte in a different table. An Error
# frame can never reach the inference, which returns early unless the parsed
# state is Ready.
#
# Known gap: one captured espresso does not rule out a non-brew routine that
# grinds (action 4) while still reporting Ready — such a cycle would display
# as Brewing. Rinse and hot water are excluded because each reports its own
# state code (8, 11); descale reads as state 4 on DL-millcore and is
# re-labelled in the parser (issue #145), never as Ready, so it cannot reach
# this inference either.
_ELETTA_ESPRESSO_ACTIONS = frozenset({4, 6, 7, 10, 11, 13, 14})
# Allow a regular 60 s poll plus clock skew. Reject older snapshots and
# frames too far ahead of Home Assistant's clock.
_ELETTA_BREW_MONITOR_TIME_TOLERANCE = 90
# Issue #113: PrimaDonna Soul coffee stages reported over LAN. The table
# contains decoded state/action/progress, not raw coffee captures; retain the
# full millcore monitor framing/CRC witness and do not generalise to cloud.
_MILLCORE_COFFEE_ACTIONS = frozenset({4, 5, 6, 8, 9, 10, 11, 13, 14, 16})
_MILLCORE_BREW_MONITOR_TIME_TOLERANCE = 90

COUNTER_SENSORS: dict[str, dict[str, Any]] = {
    # Core counters
    "total_beverages": {"name": "Total Beverages", "icon": "mdi:coffee", "unit": "cups"},
    "total_espressos": {"name": "Total Espressos", "icon": "mdi:coffee", "unit": "cups"},
    "espresso": {"name": "Espressos", "icon": "mdi:coffee", "unit": "cups"},
    "coffee": {"name": "Coffees", "icon": "mdi:coffee", "unit": "cups"},
    "long_coffee": {"name": "Long Coffees", "icon": "mdi:coffee-outline", "unit": "cups"},
    "doppio": {"name": "Doppios", "icon": "mdi:coffee", "unit": "cups"},
    "americano": {"name": "Americanos", "icon": "mdi:coffee-outline", "unit": "cups"},
    "cappuccino": {"name": "Cappuccinos", "icon": "mdi:coffee-maker-outline", "unit": "cups"},
    "latte_macchiato": {"name": "Latte Macchiatos", "icon": "mdi:glass-mug-variant", "unit": "cups"},
    "caffe_latte": {"name": "Caffe Lattes", "icon": "mdi:glass-mug-variant", "unit": "cups"},
    "flat_white": {"name": "Flat Whites", "icon": "mdi:coffee", "unit": "cups"},
    "espresso_macchiato": {"name": "Espresso Macchiatos", "icon": "mdi:coffee", "unit": "cups"},
    "hot_milk": {"name": "Hot Milks", "icon": "mdi:cup", "unit": "cups"},
    "cappuccino_doppio": {"name": "Cappuccino Doppios", "icon": "mdi:coffee-maker-outline", "unit": "cups"},
    "cappuccino_mix": {"name": "Cappuccino Mix", "icon": "mdi:coffee-maker-outline", "unit": "cups"},
    "hot_water": {"name": "Hot Waters", "icon": "mdi:water-boiler", "unit": "cups"},
    "tea": {"name": "Teas", "icon": "mdi:tea", "unit": "cups"},
    "coffee_pot": {"name": "Coffee Pots", "icon": "mdi:coffee-maker", "unit": "cups"},
    "brew_over_ice": {"name": "Brew Over Ice", "icon": "mdi:snowflake", "unit": "cups"},
    # PrimaDonna Soul extras (d727-d731, d742, d747-d748 from issue #3 logs)
    "cortado": {"name": "Cortados", "icon": "mdi:coffee", "unit": "cups"},
    "long_black": {"name": "Long Blacks", "icon": "mdi:coffee-outline", "unit": "cups"},
    "travel_mug": {"name": "Travel Mugs", "icon": "mdi:coffee-to-go-outline", "unit": "cups"},
    "preground_brews": {"name": "Pre-ground Brews", "icon": "mdi:grain", "unit": "cups"},
    "beverages_modified": {"name": "Modified Beverages", "icon": "mdi:cog-outline", "unit": "cups"},
    "beverages_aborted": {"name": "Aborted Brews", "icon": "mdi:cancel", "unit": "times"},
    "beverages_doubled": {"name": "Double Shots", "icon": "mdi:multiplication", "unit": "times"},
    # Maintenance
    # d551 is the raw value behind grounds_percentage, not a lifetime count:
    # it fell 1627 -> 346 when the container was emptied (#112).
    "grounds_count": {"name": "Grounds Container (raw)", "icon": "mdi:delete-variant"},
    "grounds_percentage": {"name": "Grounds Container", "icon": "mdi:delete-variant", "unit": "%"},
    "descale_count": {"name": "Descales Done", "icon": "mdi:water-check", "unit": "times"},
    "descale_progress": {"name": "Descale Progress", "icon": "mdi:water-alert", "unit": "%"},
    "total_water_ml": {"name": "Total Water Used", "icon": "mdi:water", "unit": "L", "scale": 0.001},
    "filter_percentage": {"name": "Water Filter Usage", "icon": "mdi:filter", "unit": "%"},
    "filter_replacements": {"name": "Filter Replacements", "icon": "mdi:filter-check", "unit": "times"},
    "water_through_filter_ml": {"name": "Water Through Filter", "icon": "mdi:water", "unit": "L", "scale": 0.001},
    # PrimaDonna Soul specific totals
    "total_black_beverages": {"name": "Total Black Beverages", "icon": "mdi:coffee", "unit": "cups"},
    "total_bw_beverages": {"name": "Total Black+White Beverages", "icon": "mdi:coffee", "unit": "cups"},
    # Key name is historical (entity-id continuity); d703_tot_bev_w is the
    # white (milk-only) total on the PrimaDonna split layout (#112).
    "total_water_beverages": {"name": "Total White Beverages", "icon": "mdi:cup", "unit": "cups"},
    "milk_clean_count": {"name": "Milk Cleans", "icon": "mdi:spray-bottle", "unit": "times"},
    "beverages_since_descale": {
        "name": "Beverages Since Descale Warning",
        "icon": "mdi:counter",
        "unit": "cups",
    },
    # Bean system usage (PrimaDonna Soul, d721-d726)
    "bean_system_1_uses": {"name": "Bean Profile 1 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    "bean_system_2_uses": {"name": "Bean Profile 2 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    "bean_system_3_uses": {"name": "Bean Profile 3 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    "bean_system_4_uses": {"name": "Bean Profile 4 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    "bean_system_5_uses": {"name": "Bean Profile 5 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    "bean_system_6_uses": {"name": "Bean Profile 6 Uses", "icon": "mdi:seed-outline", "unit": "cups"},
    # Computed
    "computed_total": {"name": "Total All Beverages", "icon": "mdi:coffee", "unit": "cups"},
    # Custom / other
    "usage_tot_custom_b_bw": {"name": "Custom Beverages", "icon": "mdi:coffee-to-go", "unit": "cups"},
    "other_tot_bev_other": {"name": "Other Beverages", "icon": "mdi:cup", "unit": "cups"},
}


def _device_info(dsn: str, model: str, device_name: str, sw_version: str | None) -> dict[str, Any]:
    """Build consistent device_info dict."""
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, dsn)},
        "name": device_name,
        "manufacturer": "De'Longhi",
        "model": model,
    }
    if sw_version:
        info["sw_version"] = sw_version
    return info


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up sensor entities."""
    data: dict[str, Any] = hass.data[DOMAIN][entry.entry_id]
    coordinator: DeLonghiCoordinator = data["coordinator"]
    dsn: str = data["dsn"]
    model: str = data["model"]
    device_name: str = data["device_name"]
    sw_version: str | None = data.get("sw_version")

    entities: list[SensorEntity] = []

    # Status sensor
    entities.append(
        DeLonghiStatusSensor(coordinator, dsn, model, device_name, sw_version, oem_model=entry.data.get("model"))
    )

    # Profile sensor
    entities.append(DeLonghiProfileSensor(coordinator, dsn, model, device_name, sw_version))

    # Bean system sensor
    entities.append(DeLonghiBeanSensor(coordinator, dsn, model, device_name, sw_version))

    # Blocking alarms aggregator — surfaces *why* the machine refuses to
    # complete Turning On (or to brew) instead of leaving the user guessing.
    entities.append(DeLonghiBlockingAlarmsSensor(coordinator, dsn, model, device_name, sw_version))

    # API rate/total counters — diagnostic, disabled by default (issue #45).
    entities.append(DeLonghiApiUsageSensor(coordinator, dsn, model, device_name, sw_version))
    entities.append(DeLonghiLanDiagnosticSensor(coordinator, dsn, model, device_name, sw_version))

    # Counter sensors — always create all; unsupported ones show as "unavailable"
    for key, meta in COUNTER_SENSORS.items():
        entities.append(DeLonghiCounterSensor(coordinator, dsn, model, device_name, sw_version, key, meta))

    async_add_entities(entities)


class DeLonghiStatusSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Machine status sensor."""

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
        *,
        oem_model: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        # Deliberately an equality on one OEM id, not a prefix match. Both
        # DL-striker-cb and DL-striker-best are marketed as Eletta Explore
        # (const.py maps both), but _ELETTA_ESPRESSO_ACTIONS was captured on
        # DL-striker-cb only. An unverified sibling keeps the plain cloud state
        # rather than a guessed inference: widen it on a capture, not by analogy.
        self._eletta_brew_display = oem_model == "DL-striker-cb"
        self._millcore_brew_display = oem_model == "DL-millcore"
        self._attr_unique_id = f"{dsn}_status"
        self._attr_has_entity_name = True
        self._attr_translation_key = "machine_status"
        self._attr_icon = "mdi:coffee-maker"
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> str:
        """Return current machine state."""
        data = self.coordinator.data
        state = data.get("machine_state", "Unknown")
        if state != "Ready" or not (self._eletta_brew_display or self._millcore_brew_display):
            return state

        if self._millcore_brew_display:
            source = "lan"
            actions = _MILLCORE_COFFEE_ACTIONS
            tolerance = _MILLCORE_BREW_MONITOR_TIME_TOLERANCE
        else:
            source = "cloud"
            actions = _ELETTA_ESPRESSO_ACTIONS
            tolerance = _ELETTA_BREW_MONITOR_TIME_TOLERANCE

        # Apply the inference to the display only. The observed hot-water
        # cycle shared action 6 but had an explicit machine state.
        action = data.get("monitor_action")
        progress = data.get("monitor_progress")
        timestamp = data.get("monitor_ts")
        if (
            data.get("monitor_source") != source
            or data.get("monitor_stale") is not False
            or type(action) is not int
            or action not in actions
            or type(progress) is not int
            or not 0 <= progress <= 100
            or type(timestamp) is not int
            or abs(time() - timestamp) > tolerance
        ):
            return state

        # Require the full frame format verified on both firmware families
        # (millcore idle fixture #3/#10, Eletta #83/#89), and confirm that
        # its state, action and progress all came from the same sample.
        frame = DeLonghiApi.decode_monitor_payload(data.get("monitor_raw"))
        if (
            frame is not None
            and len(frame) == 23
            and frame.startswith(b"\xd0\x12\x75\x0f")
            and frame[9:12] == bytes((7, action, progress))
            and DeLonghiApi.monitor_timestamp(frame) == timestamp
            and crc_hqx(frame[:-6], 0x1D0F) == int.from_bytes(frame[-6:-4], "big")  # CRC-16/SPI-FUJITSU
        ):
            return "Brewing"
        return state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes.

        Issue #45: this dict used to carry ``api_calls_hour`` and
        ``api_total_calls``. Both move on almost every 60 s poll, and HA
        treats an attribute-only change as a state change — so the recorder
        stored a row per minute even with the machine Off (one reporter:
        128k rows / 90 days, 128k of them attribute-only). Everything here
        must therefore stay stable while the machine idles; the API counters
        moved to ``DeLonghiApiUsageSensor``, an entity whose whole job is to
        count and that is disabled by default.
        """
        alarms: list[dict[str, Any]] = self.coordinator.data.get("alarms", [])
        lan: dict[str, Any] = self.coordinator.data.get("lan_config", {})
        attrs: dict[str, Any] = {
            "cloud_status": self.coordinator.data.get("status", "UNKNOWN"),
            "profile": self.coordinator.data.get("profile", 0),
            "active_alarms": [a["name"] for a in alarms],
            "alarm_count": len(alarms),
            # Issue #148: let automations tell a genuine Off from a frozen
            # frame. monitor_both_stale is True only when neither the
            # cloud nor the LAN monitor source is fresh; both attributes
            # flip rarely, so the recorder cost of #45 does not apply.
            "monitor_source": self.coordinator.data.get("monitor_source", "cloud"),
            "monitor_both_stale": self.coordinator.data.get("monitor_both_stale", False),
        }
        action = self.coordinator.data.get("monitor_action")
        if action is not None:
            attrs["monitor_action"] = action
            attrs["monitor_progress"] = self.coordinator.data.get("monitor_progress")
        if lan:
            attrs["lan_enabled"] = lan.get("lan_enabled", False)
            attrs["lan_ip"] = lan.get("lan_ip")

        # ContentStack catalog info
        catalog = self.coordinator.data.get("drink_catalog", {})
        if catalog:
            attrs["contentstack_drinks"] = len(catalog)
        return attrs


class DeLonghiLanDiagnosticSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Last applied LAN monitor and last LAN activity, for issue #97."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_has_entity_name = True
    _attr_name = "LAN monitor diagnostic"
    _attr_icon = "mdi:lan"

    def __init__(self, coordinator, dsn, model, device_name, sw_version):
        super().__init__(coordinator)
        self._attr_unique_id = f"{dsn}_lan_monitor_diagnostic"
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> str | None:
        return self.coordinator.last_lan_monitor_utc

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        server = self.coordinator._lan_server  # noqa: SLF001
        return {
            "last_lan_activity": server.last_activity_utc if server is not None else None,
            # Poll/push freshness without handshakes: the gap between
            # the two is the issue #148 poll-stall signature.
            "last_lan_poll": server.last_poll_utc if server is not None else None,
        }


class DeLonghiApiUsageSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Cloud API usage counters (issue #45).

    Split out of the status sensor on purpose: a counter is *supposed* to
    change on every poll, so it belongs on an entity that is allowed to
    churn, not on the machine-state sensor whose attributes the recorder has
    to be able to dedupe. Diagnostic category and disabled by default — the
    numbers exist to triage rate-limit / ban reports, not to be dashboard
    material. Users who enable it get the per-poll history they asked for.

    Named with ``_attr_name`` instead of a ``translation_key`` on purpose:
    adding a key here would mean touching every file in ``translations/``,
    and an opt-in debug entity does not earn that.
    """

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._attr_unique_id = f"{dsn}_api_usage"
        self._attr_name = "API usage"
        self._attr_icon = "mdi:cloud-sync"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_entity_registry_enabled_default = False
        self._attr_native_unit_of_measurement = "calls"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> int:
        """Total cloud API calls since HA started (RateLimitTracker)."""
        return self.coordinator.data.get("api_total_calls", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Calls inside the rate limiter's sliding window (1 h)."""
        return {"calls_last_hour": self.coordinator.data.get("api_rate", 0)}


# Sensors that go down (not monotonically increasing): percentages, plus
# grounds_count — the raw fill level behind grounds_percentage (#112).
_MEASUREMENT_SENSORS = {"grounds_percentage", "grounds_count", "descale_progress", "filter_percentage"}


class DeLonghiCounterSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Beverage counter sensor."""

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
        counter_key: str,
        meta: dict[str, str],
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._counter_key = counter_key
        self._scale: float | None = meta.get("scale")
        self._non_numeric_warned = False  # one warning per entity for string counters
        self._attr_unique_id = f"{dsn}_{counter_key}"
        self._attr_has_entity_name = True
        self._attr_translation_key = counter_key
        self._attr_icon = meta["icon"]
        self._attr_native_unit_of_measurement = meta.get("unit")
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)
        if self._scale:
            self._attr_suggested_display_precision = 1
        # Fill/percentage sensors go up and down — MEASUREMENT, not TOTAL_INCREASING
        if counter_key in _MEASUREMENT_SENSORS:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        else:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    def available(self) -> bool:
        """Return True only when the underlying counter source exists.

        When the machine firmware does not expose this counter at all
        (e.g. ``descale_progress`` on PrimaDonna Soul), the key is simply
        missing from ``coordinator.data['counters']``. Reporting the
        sensor as unavailable is the correct HA semantic — users see
        ``unavailable`` instead of ``unknown`` and alerting rules skip
        it. A counter that exists but equals ``0`` remains available.
        See issue #3 (jostrasser).

        A counter that only has a user-supplied baseline (cloud key
        missing because firmware never pushed it) is also considered
        available — that's the point of the override.
        """
        if not super().available:
            return False
        counters: dict[str, Any] = self.coordinator.data.get("counters", {})
        if self._counter_key in counters:
            return True
        baseline_store = getattr(self.coordinator, "local_baseline", None)
        return isinstance(baseline_store, LocalBaselineStore) and baseline_store.get(self._counter_key) is not None

    @property
    def native_value(self) -> float | int | None:
        """Return current counter value, masked by the local baseline.

        The cloud value (firmware → Ayla → HA) is the source of truth as
        long as it keeps up. When the firmware stops pushing a counter
        (Eletta Explore d5XX/d7XX silent freeze, see local_baseline.py)
        users record the machine UI value via ``set_baseline_from_screen``
        and we expose ``max(cloud, baseline)``. The cloud reclaims the
        sensor automatically as soon as it pushes a higher value, so
        TOTAL_INCREASING semantics are never violated.
        """
        counters: dict[str, Any] = self.coordinator.data.get("counters", {})
        val = counters.get(self._counter_key)

        baseline_store = getattr(self.coordinator, "local_baseline", None)
        if isinstance(baseline_store, LocalBaselineStore):
            val = baseline_store.merge(self._counter_key, val)

        # Numeric guard (audit 2026-11-05): ``parse_counters`` keeps a counter
        # it cannot ``int()`` as a raw string; ``str * 0.001`` raised TypeError
        # and broke the entity. Returning the string was NOT a fix either —
        # with a state_class/unit set, HA's SensorEntity.state validates
        # numerically and raises ValueError on every state write instead.
        # Non-numeric values therefore yield ``None`` (entity goes ``unknown``,
        # self-healing on the next numeric push), warned about once.
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            if val is not None and not self._non_numeric_warned:
                self._non_numeric_warned = True
                _LOGGER.warning(
                    "Counter %r received non-numeric value of type %s from the cloud; "
                    "sensor stays unknown until a numeric value arrives",
                    self._counter_key,
                    type(val).__name__,
                )
            return None
        if self._scale:
            return round(val * self._scale, 1)
        return val

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Snapshot age for this counter, plus the baseline override details."""
        # The age describes the cloud datapoint. When the merge displays the
        # manual baseline instead, that age belongs to a number the user is not
        # looking at -- a fresh age beside a hand-entered count would claim the
        # screen reading was just measured. So it is dropped while the baseline
        # supplies the state, and returns on its own once the cloud catches up.
        attrs: dict[str, Any] = {} if self._baseline_supplies_display() else dict(self._snapshot_attributes())
        attrs.update(self._baseline_attributes())
        return attrs

    def _baseline_supplies_display(self) -> bool:
        """True when ``native_value`` shows the hand-entered baseline.

        Mirrors ``LocalBaselineStore.merge`` exactly -- ``max(cloud, baseline)``,
        cloud on an incomparable pair -- because the snapshot age has to be
        suppressed for precisely the values the merge replaces, no more and no
        less. A looser rule would hide a real age; a tighter one would keep
        lying beside a baseline.
        """
        store = getattr(self.coordinator, "local_baseline", None)
        if not isinstance(store, LocalBaselineStore):
            return False
        baseline = store.get(self._counter_key)
        if baseline is None:
            return False
        cloud_val = (self.coordinator.data.get("counters") or {}).get(self._counter_key)
        if cloud_val is None:
            return True
        try:
            return not (cloud_val >= baseline)
        except TypeError:
            return False

    def _snapshot_attributes(self) -> dict[str, Any]:
        """How old the cloud value behind this counter actually is (issue #135).

        ``snapshot_at`` is the Ayla ``data_updated_at`` of the property that fed
        *this* counter, ``snapshot_age_min`` how long ago that was. Issue #112
        established that the machine, not the integration, decides the cadence —
        a weekly batch push on DL-millcore, irregular on DL-striker-cb — so a
        number that has not moved can be perfectly healthy. Without an age the
        user cannot tell that apart from a dead pipeline, and assumes the worst.

        Deliberately per-counter: a machine-wide "newest counter timestamp"
        would print a fresh age on a counter whose own property last moved a
        week ago, which is worse than saying nothing.
        """
        freshness = self.coordinator.data.get("counters_updated_at")
        if not isinstance(freshness, dict):
            return {}
        stamp = freshness.get(self._counter_key)
        if not isinstance(stamp, str):
            return {}
        try:
            updated = datetime.fromisoformat(stamp)
        except ValueError:
            return {}
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        # Rounded, not floored: the stamp is produced seconds ago on a full
        # refresh, and flooring would report a brand-new snapshot as 0 minutes
        # old only by luck of when the state was written. Clamped at zero for a
        # device clock running slightly ahead of Home Assistant's.
        age_min = max(0, round((datetime.now(UTC) - updated).total_seconds() / 60))
        return {"snapshot_at": updated.isoformat(), "snapshot_age_min": age_min}

    def _baseline_attributes(self) -> dict[str, Any]:
        """Expose cloud value + baseline so the override is debuggable.

        Only emit attrs when a baseline exists — keeps the entity card
        clean for users who never touch this feature.
        """
        baseline_store = getattr(self.coordinator, "local_baseline", None)
        if not isinstance(baseline_store, LocalBaselineStore):
            return {}
        baseline = baseline_store.get(self._counter_key)
        if baseline is None:
            return {}
        counters: dict[str, Any] = self.coordinator.data.get("counters", {})
        cloud_val = counters.get(self._counter_key)
        # Numeric-only scaling — same string-counter guard as native_value
        # (audit 2026-11-05): ``str * 0.001`` raised TypeError here too.
        if isinstance(cloud_val, (int, float)) and not isinstance(cloud_val, bool) and self._scale:
            cloud_display = round(cloud_val * self._scale, 1)
        else:
            cloud_display = cloud_val
        if self._scale:
            baseline_display = round(baseline * self._scale, 1)
        else:
            baseline_display = baseline
        # ``cloud_val < baseline`` must be type-guarded (audit 2026-11-05):
        # ``parse_counters`` keeps non-numeric counter values as raw strings,
        # and comparing ``str < int`` raises TypeError — which HA turns into a
        # broken entity (the attribute property blows up every state write).
        # LocalBaselineStore.merge() already guards the same comparison; this
        # attribute path was the unguarded twin. On incompatible types the
        # cloud value lost, so the baseline is what the sensor shows.
        try:
            baseline_wins = cloud_val is not None and cloud_val < baseline
        except TypeError:
            baseline_wins = True
        source = "baseline" if (cloud_val is None or baseline_wins) else "cloud"
        # Issue #90: a baseline is a number somebody read off a screen on some
        # date, not a measurement with a live age. Say when it was entered and
        # how long the cloud has been under it, so a frozen 1476 can never be
        # mistaken for a count that is merely slow to update.
        # Two shapes on purpose: `baseline_set_at` is prose on the card, so an
        # undated entry reads "unknown"; `baseline_age_days` is numeric, so an
        # undated entry is a real None and templates stay `is none` instead of
        # comparing against a magic string.
        streak = 0
        masking = self.coordinator.data.get("baseline_masking")
        if isinstance(masking, dict):
            streak = masking.get(self._counter_key, 0)
        age = baseline_store.age_days(self._counter_key)
        return {
            "cloud_value": cloud_display,
            "baseline_value": baseline_display,
            "source": source,
            "baseline_set_at": baseline_store.get_set_at(self._counter_key),
            "baseline_age_days": age,
            "cloud_below_baseline_refreshes": streak,
            "baseline_stale": streak >= BASELINE_MASK_ALERT_REFRESHES,
        }


class DeLonghiProfileSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Active user profile sensor."""

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._attr_unique_id = f"{dsn}_active_profile"
        self._attr_has_entity_name = True
        self._attr_translation_key = "active_profile"
        self._attr_icon = "mdi:account"
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> str:
        """Return active profile name.

        Authoritative source is the cloud property `active_profile` (refreshed
        every 10min in the full refresh cycle). The monitor `profile` byte is
        used only as a stale fallback when the cloud value is absent — it can
        report the *last brewed* profile instead of the *currently selected*
        one, leading to drift between the sensor state and the attributes.
        """
        active = self._resolve_active_profile_id()
        if active is None:
            return "Unknown"
        profiles = self.coordinator.data.get("profiles", {})
        profile = profiles.get(active, {})
        return profile.get("name", f"Profile {active}")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return all profiles as attributes."""
        active = self._resolve_active_profile_id()
        profiles = self.coordinator.data.get("profiles", {})
        attrs: dict[str, Any] = {
            "active_profile_id": active,
            # Surface the monitor byte too so debug can see when cloud / monitor
            # diverge (a non-issue normally, but useful for support reports).
            "monitor_profile_id": self.coordinator.data.get("profile", 0),
            # Issue #146: on 0x75 frames the monitor byte is the attached
            # accessory, not a profile — surface it under its real name.
            "monitor_accessory_id": self.coordinator.data.get("accessory"),
        }
        for pid, pdata in profiles.items():
            attrs[f"profile_{pid}_name"] = pdata.get("name", "")
            attrs[f"profile_{pid}_color"] = pdata.get("color", "")
            attrs[f"profile_{pid}_figure"] = pdata.get("figure", "")
        return attrs

    def _resolve_active_profile_id(self) -> int | None:
        """Cloud `active_profile` first, monitor `profile` as fallback.

        Issue #78: returns ``None`` when neither reports a real in-range slot
        (1-5) — the sensor shows "Unknown" rather than inventing Profile 1.
        """
        cloud = self.coordinator.data.get("active_profile")
        if isinstance(cloud, int) and 1 <= cloud <= 5:
            return cloud
        monitor = self.coordinator.data.get("profile")
        if isinstance(monitor, int) and 1 <= monitor <= 5:
            return monitor
        return None


class DeLonghiBeanSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Bean Adapt system sensor."""

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._attr_unique_id = f"{dsn}_bean_system"
        self._attr_has_entity_name = True
        self._attr_translation_key = "bean_system"
        self._attr_icon = "mdi:seed"
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> int:
        """Return number of bean profiles configured."""
        beans = self.coordinator.data.get("beans", [])
        return len(beans)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return all bean profiles + ContentStack bean adapt calibration."""
        beans = self.coordinator.data.get("beans", [])
        attrs: dict[str, Any] = {}
        for bean in beans:
            bid = bean["id"]
            attrs[f"bean_{bid}_name"] = bean.get("name", "")
            attrs[f"bean_{bid}_english"] = bean.get("english_name", "")
            # Raw Bean Adapt parameter tail — exposed verbatim so users can
            # share captures for issue #7 without an invented decoder.
            raw_hex = bean.get("raw_params_hex", "")
            if raw_hex:
                attrs[f"bean_{bid}_raw_params_hex"] = raw_hex

        # Global Bean Adapt parameter block (d260_beansystem_par).
        bs_par = self.coordinator.data.get("bean_system_par", {})
        if isinstance(bs_par, dict) and bs_par.get("raw_hex"):
            attrs["bean_system_par_raw_hex"] = bs_par["raw_hex"]
            attrs["bean_system_par_bytes"] = bs_par.get("raw_bytes", 0)

        # ContentStack bean adapt calibration data
        ba = self.coordinator.data.get("bean_adapt", {})
        if ba:
            attrs["bean_types"] = ba.get("bean_types", [])
            attrs["roasting_levels"] = ba.get("roasting_levels", [])
            attrs["taste_feedback"] = ba.get("taste_feedback", [])
            attrs["grinder_range"] = (
                f"{ba.get('grinder_min', 0)}-{ba.get('grinder_max', 0)} step={ba.get('grinder_step', 0)}"
            )
            attrs["flow_range"] = f"{ba.get('flow_min', 0)}-{ba.get('flow_max', 0)} delta={ba.get('flow_delta', 0)}"
            attrs["preinfusion_water"] = f"{ba.get('preinfusion_water_min', 0)}-{ba.get('preinfusion_water_max', 0)} mL"
            for bt in ba.get("bean_table", []):
                attrs[f"powder_qty_{bt.get('bean_type', '').replace(' ', '_').lower()}"] = bt.get("powder_quantity", "")
            for rt in ba.get("roasting_table", []):
                level = rt.get("roast_level", "").lower()
                attrs[f"roast_{level}_stoichio"] = rt.get("stoichio_ratio", "")
                attrs[f"roast_{level}_machine_level"] = rt.get("machine_roasting_level", "")
                attrs[f"roast_{level}_temperature"] = rt.get("temperature", "")

        attrs["coffee_beans_catalog_count"] = self.coordinator.data.get("coffee_beans_count", 0)
        return attrs


class DeLonghiBlockingAlarmsSensor(CoordinatorEntity[DeLonghiCoordinator], SensorEntity):
    """Aggregator sensor for *blocking* alarms — those that prevent the
    machine from completing Turning On → Ready, or that prevent any brew.

    State = number of blocking alarms currently active.
    Attributes:
      - blocking_alarms (list[str]) — human-readable names
      - blocking_bits   (list[int]) — raw alarm bits, useful for automations
      - is_blocking_power_on (bool) — True iff at least one blocking alarm is set
      - all_active_alarms (list[str]) — every active alarm, blocking or not
    """

    _attr_icon = "mdi:alert-circle"

    def __init__(
        self,
        coordinator: DeLonghiCoordinator,
        dsn: str,
        model: str,
        device_name: str,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._attr_unique_id = f"{dsn}_blocking_alarms"
        self._attr_has_entity_name = True
        self._attr_translation_key = "blocking_alarms"
        self._attr_device_info = _device_info(dsn, model, device_name, sw_version)

    @property
    def native_value(self) -> int:
        alarms: list[dict[str, Any]] = self.coordinator.data.get("alarms", []) or []
        return sum(1 for a in alarms if a.get("bit") in BLOCKING_ALARM_BITS)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        alarms: list[dict[str, Any]] = self.coordinator.data.get("alarms", []) or []
        blocking = [a for a in alarms if a.get("bit") in BLOCKING_ALARM_BITS]
        return {
            "blocking_alarms": [_alarm_label(a) for a in blocking],
            "blocking_bits": [a.get("bit") for a in blocking],
            "is_blocking_power_on": bool(blocking),
            "all_active_alarms": [_alarm_label(a) for a in alarms],
        }


def _alarm_label(alarm: dict[str, Any]) -> str:
    """Resolve a human-readable label for an alarm dict."""
    name = alarm.get("name")
    if isinstance(name, str) and name:
        return name
    bit = alarm.get("bit")
    return f"bit{bit}" if bit is not None else "unknown"
