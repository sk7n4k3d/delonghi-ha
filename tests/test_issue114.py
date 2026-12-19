"""Issue #114 — LAN bean-slot pushes must refresh the Bean System sensor.

``coordinator.data["beans"]`` is rebuilt only by the cloud full refresh, so a
bean slot change pushed on the LAN socket stayed invisible on
``sensor.*_bean_system`` for minutes. Re-parse the pushed slot and merge it
into the cached bean list; every other sensor/data value must stay untouched.
"""

import asyncio
import base64
import copy
from unittest.mock import MagicMock

from custom_components.delonghi_coffee.api import DeLonghiApi
from custom_components.delonghi_coffee.sensor import DeLonghiBeanSensor
from tests.test_coordinator import _make_coord


def _slot_value(local: str = "Arabica", english: str = "Arabica", tail: bytes = b"\x0a\x02\x04\x00\x00") -> str:
    """Encode one ``d250..d256_beansystem_N`` property value (raw ECAM payload)."""
    data = local.encode("utf-16-be").ljust(20, b"\x00") + english.encode("utf-16-be").ljust(20, b"\x00") + tail
    raw = b"\xd0\x20\x00\xf0\x00" + data + b"\x00\x00"
    return base64.b64encode(raw).decode()


def _make_bean_coord():
    coord, _, api = _make_coord()
    api.parse_bean_systems = DeLonghiApi.parse_bean_systems.__get__(api)
    initial = api.parse_bean_systems(
        {
            "d250_beansystem_0": {"value": _slot_value("Arabica", "Arabica", b"\x0a\x02\x04\x00\x00")},
            "d255_beansystem_5": {"value": _slot_value("Robusta", "Robusta", b"\x0a\x02\x04\x00\x00")},
        }
    )
    coord._cached_beans = initial
    coord.data = {
        "status": "READY",
        "machine_state": "Ready",
        "counters": {"total_coffees": 12},
        "profiles": {"active": 1, "profiles": {1: {"name": "Default"}}},
        "beans": initial,
    }
    coord.async_set_updated_data = MagicMock()
    return coord, api


class TestLanBeanSlotRefresh:
    def test_bean_slot_push_updates_the_matching_slot_immediately(self):
        coord, api = _make_bean_coord()
        before = copy.deepcopy(coord.data)

        asyncio.run(
            coord._on_lan_property(
                {
                    "property": {
                        "name": "d255_beansystem_5",
                        "value": _slot_value("Robusta", "Robusta", b"\x0a\x02\x04\x00\x01"),
                    }
                }
            )
        )

        pushed = coord.async_set_updated_data.call_args.args[0]
        assert [bean["id"] for bean in pushed["beans"]] == [0, 5]
        assert pushed["beans"][1]["name"] == "Robusta"
        assert pushed["beans"][1]["raw_params_hex"].endswith("01")
        # the other configured profile is kept exactly as it was
        assert pushed["beans"][0] == before["beans"][0]
        # cached list is replaced too, so the next light poll serves it
        assert coord._cached_beans is pushed["beans"]
        # no on-demand cloud request was needed
        api.get_properties.assert_not_called()

    def test_bean_system_sensor_attributes_show_the_new_selection(self):
        coord, _api = _make_bean_coord()
        asyncio.run(
            coord._on_lan_property(
                {
                    "property": {
                        "name": "d255_beansystem_5",
                        "value": _slot_value("Robusta", "Robusta", b"\x0a\x02\x04\x00\x01"),
                    }
                }
            )
        )
        coord.data = coord.async_set_updated_data.call_args.args[0]
        sensor = DeLonghiBeanSensor(coord, "DSN-1", "DL-millcore", "Machine", None)
        # The state is the number of configured profiles and does not change on
        # a selection; the selection is visible in the profile attributes.
        assert sensor.native_value == 2
        attrs = sensor.extra_state_attributes
        assert attrs["bean_5_raw_params_hex"].endswith("01")
        assert attrs["bean_0_raw_params_hex"].endswith("00")

    def test_other_data_is_untouched(self):
        coord, _api = _make_bean_coord()
        before = copy.deepcopy(coord.data)
        new_value = _slot_value("Robusta", "Robusta", b"\x0a\x02\x04\x00\x01")

        asyncio.run(coord._on_lan_property({"property": {"name": "d255_beansystem_5", "value": new_value}}))

        pushed = coord.async_set_updated_data.call_args.args[0]
        for key, value in before.items():
            if key == "beans":
                continue
            assert pushed[key] == value
        assert pushed["lan_properties"]["d255_beansystem_5"] == new_value

    def test_non_bean_lan_push_leaves_beans_untouched(self):
        coord, _api = _make_bean_coord()
        before = copy.deepcopy(coord.data["beans"])

        asyncio.run(coord._on_lan_property({"property": {"name": "d701_tot_bev_b", "value": 42}}))

        pushed = coord.async_set_updated_data.call_args.args[0]
        assert pushed["beans"] == before
        assert coord._cached_beans == before
        assert coord._merge_lan_bean_slots([("d701_tot_bev_b", 42)]) is None

    def test_bean_slot_push_in_properties_array_is_merged(self):
        coord, _api = _make_bean_coord()
        asyncio.run(
            coord._on_lan_property(
                {
                    "properties": [
                        {
                            "property": {
                                "name": "d250_beansystem_0",
                                "value": _slot_value("Arabica", "Arabica", b"\x0a\x02\x04\x00\x01"),
                            }
                        },
                        {
                            "property": {
                                "name": "d255_beansystem_5",
                                "value": _slot_value("Robusta", "Robusta", b"\x0a\x02\x04\x00\x00"),
                            }
                        },
                    ]
                }
            )
        )
        pushed = coord.async_set_updated_data.call_args.args[0]
        assert pushed["beans"][0]["raw_params_hex"].endswith("01")
        assert len(pushed["beans"]) == 2

    def test_unknown_slot_name_is_not_parsed(self):
        coord, api = _make_bean_coord()
        before = copy.deepcopy(coord.data["beans"])
        assert coord._merge_lan_bean_slots([("d257_beansystem_7", _slot_value())]) is None
        assert coord._cached_beans == before
        assert api.parse_bean_systems is not None
