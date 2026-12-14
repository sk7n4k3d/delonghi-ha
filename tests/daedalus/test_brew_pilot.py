"""Fixture-only tests for the attended Espresso pilot."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError

from custom_components.delonghi_daedalus import brew_pilot, button, warmup_state
from custom_components.delonghi_daedalus.api import DaedalusLanConnection
from custom_components.delonghi_daedalus.const import DOMAIN
from custom_components.delonghi_daedalus.warmup_state import is_pending

_STATUS = {
    "Status": "Idle",
    "CurrMode": 7,
    "accessories.None": True,
    "peripherals.TankPresence": True,
    "peripherals.DripPresence": True,
    "alarms.TankLevel": False,
    "alarms.TankPresence": False,
    "alarms.NoCoffee": False,
    "alarms.Waste": False,
    "alarms.General": False,
}
_CAPABILITIES = {"FWWiFiVersion": "1.1.25", "DLAWSAgentVersion": "1.0.9"}
_OK = {"Response": "OK", "RecipeId": 1, "ProfileId": 1, "AppId": "MCL"}


@pytest.mark.parametrize(
    "changed",
    [
        {"Status": "Busy"},
        {"alarms.TankPresence": True},
        {"alarms.TankLevel": None},
        {"alarms.TankOpen": True},
        {"peripherals.DripPresence": False},
        {"peripherals.HotJug": True},
        {"accessories.Water": True},
        {"accessories.None": False},
    ],
)
def test_readiness_withholds_brew_when_a_required_signal_fails(changed):
    now = time.time()
    assert brew_pilot.ready_for_espresso(_STATUS, now)
    assert not brew_pilot.ready_for_espresso({**_STATUS, **changed}, now)
    assert not brew_pilot.ready_for_espresso(_STATUS, now - 121)
    assert not brew_pilot.ready_for_espresso(_STATUS, now + 60)


def _pilot():
    stamp = int(time.time()) - 1
    entry = SimpleNamespace(
        entry_id="test-entry",
        disabled_by=None,
        state=ConfigEntryState.LOADED,
        data={
            "model": "ECAM470.80",
            "pool": "EU",
            "brew_pilot": True,
            "cloud_telemetry": True,
            "lan_tls_fingerprint": "ab" * 32,
            "jwt": "fixture",
            "serial_number": "TEST",
        },
    )
    lan = SimpleNamespace(request_reply=AsyncMock(return_value=_OK))
    coordinator = SimpleNamespace(
        entry=entry,
        serial_number="TEST",
        machine_name="fixture-machine",
        http_session=object(),
        lan_connection=lan,
        device=SimpleNamespace(info=lambda: {}),
        data={
            "cloud": {
                "status_flat": _STATUS,
                "capabilities_flat": _CAPABILITIES,
                "status_reported_at": {"Status": stamp},
            },
        },
    )
    entity = button.DaedalusBrewButton(coordinator, pending=False)
    entity.enabled = True
    entity._context = SimpleNamespace(user_id="fixture-admin")
    entity.hass = SimpleNamespace(
        data={},
        auth=SimpleNamespace(async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=True))),
        config_entries=SimpleNamespace(async_entries=lambda domain: [entry] if domain == DOMAIN else []),
    )
    return entity, coordinator, stamp


@pytest.mark.parametrize("reply", [_OK, TimeoutError(), {**_OK, "RecipeId": 22}])
def test_brew_sends_once_and_requires_a_new_idle_after_acknowledgment(monkeypatch, reply):
    markers = {}

    class Store:
        def __init__(self, _hass, _version, key, *, atomic_writes):
            assert atomic_writes
            self.key = key

        async def async_save(self, marker):
            markers[self.key] = marker

        async def async_load(self):
            return markers.get(self.key)

    monkeypatch.setattr(warmup_state, "Store", Store)

    async def verify():
        entity, coordinator, stamp = _pilot()
        sender = coordinator.lan_connection.request_reply
        if isinstance(reply, Exception):
            sender.side_effect = reply
        else:
            sender.return_value = reply
        monkeypatch.setattr(button, "async_read_espresso_ready", AsyncMock(return_value=(_STATUS, stamp)))
        assert entity.available
        if reply is _OK:
            await entity.async_press()
        else:
            with pytest.raises(HomeAssistantError, match="uncertain"):
                await entity.async_press()
        assert await is_pending(entity.hass, coordinator.entry.entry_id, action="brew")
        assert not entity.available
        with pytest.raises(HomeAssistantError, match="unavailable"):
            await entity.async_press()
        sender.assert_awaited_once()
        sent = sender.await_args.kwargs
        assert sent["message"] == "BeverageRequest"
        assert sent["reply_message"] == "BeverageRequestResponse"
        assert sent["params"] == brew_pilot.espresso_parameters()
        assert len(sent["request_id"]) == 5

        coordinator.data["cloud"]["status_reported_at"]["Status"] = stamp + 5
        monkeypatch.setattr(button.time, "time", lambda: stamp + 6)
        assert entity.available is (reply is _OK)
        reloaded = button.DaedalusBrewButton(coordinator, pending=True)
        assert not reloaded.available

    asyncio.run(verify())


def test_brew_disabled_for_wrong_model_or_disconnected_lan(monkeypatch):
    async def verify():
        entity, coordinator, stamp = _pilot()
        read = AsyncMock(return_value=(_STATUS, stamp))
        monkeypatch.setattr(button, "async_read_espresso_ready", read)
        coordinator.entry.data["model"] = "ECAM63070"
        assert not entity.available
        coordinator.entry.data["model"] = "ECAM47080"
        coordinator.lan_connection = None
        assert not entity.available
        with pytest.raises(HomeAssistantError, match="unavailable"):
            await entity.async_press()
        read.assert_not_awaited()

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("owner", "status_override", "error"),
    [
        ({}, {}, None),
        ({"machineModel": "ECAM63070"}, {}, "owner account"),
        ({"machineName": "other-machine"}, {}, "owner account"),
        ({"status": "OFFLINE"}, {}, "owner account"),
        ({}, {"Status": "Busy"}, "recent Idle report"),
    ],
)
def test_preflight_checks_current_owner_model_and_report(monkeypatch, owner, status_override, error):
    async def verify():
        _, coordinator, stamp = _pilot()
        directory = AsyncMock(return_value={"machineModel": "ECAM47080", "machineName": "fixture-machine", **owner})
        fetch = AsyncMock(
            return_value={
                "MachineStatus": {
                    "state": {
                        "reported": {
                            "Status": "Idle",
                            "CurrMode": 7,
                            "accessories": {"None": True},
                            "peripherals": {"TankPresence": True, "DripPresence": True},
                            "alarms": dict.fromkeys(
                                ("TankLevel", "TankPresence", "NoCoffee", "Waste", "General"), False
                            ),
                            **status_override,
                        }
                    },
                    "metadata": {"reported": {"Status": {"timestamp": stamp}}},
                },
                "MachineCapabilities": {"state": {"reported": _CAPABILITIES}},
            }
        )
        client = Mock(return_value=SimpleNamespace(fetch=fetch))
        monkeypatch.setattr(brew_pilot, "fetch_owned_device", directory)
        monkeypatch.setattr(brew_pilot, "ShadowClient", client)

        if error is None:
            assert await brew_pilot.async_read_espresso_ready(coordinator) == (_STATUS, stamp)
        else:
            with pytest.raises(HomeAssistantError, match=error):
                await brew_pilot.async_read_espresso_ready(coordinator)
        directory.assert_awaited_once_with(coordinator.http_session, serial="TEST", jwt="fixture")
        if error == "owner account":
            client.assert_not_called()
        else:
            client.assert_called_once_with(coordinator.http_session, thing_name="fixture-machine", jwt="fixture")
            fetch.assert_awaited_once()

    asyncio.run(verify())


def test_concurrent_presses_and_lan_change_during_preflight_cannot_send(monkeypatch):
    async def verify():
        entity, coordinator, stamp = _pilot()
        sender = coordinator.lan_connection.request_reply
        read_started, read_complete = asyncio.Event(), asyncio.Event()

        async def read(_coordinator):
            read_started.set()
            await read_complete.wait()
            return _STATUS, stamp

        save_pending = AsyncMock()
        monkeypatch.setattr(button, "async_read_espresso_ready", read)
        monkeypatch.setattr(button, "save_pending", save_pending)

        first_press = asyncio.create_task(entity.async_press())
        await asyncio.wait_for(read_started.wait(), timeout=1)
        with pytest.raises(HomeAssistantError, match="unavailable"):
            await entity.async_press()
        coordinator.lan_connection = None
        read_complete.set()
        with pytest.raises(HomeAssistantError, match="No brew request was sent"):
            await first_press
        sender.assert_not_awaited()
        assert [call.args[2] for call in save_pending.await_args_list] == [True, False]

    asyncio.run(verify())


def test_existing_lan_reader_matches_only_the_expected_response():
    async def verify():
        sent = asyncio.Event()
        responses = asyncio.Queue()
        frames = []

        async def send(frame):
            frames.append(json.loads(frame))
            sent.set()

        async def receive(**_kwargs):
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(await responses.get()))

        connection = DaedalusLanConnection(ws=SimpleNamespace(send_str=send, receive=receive), connection_id=42)
        command = asyncio.create_task(
            connection.request_reply(
                request_id="p1234",
                message="BeverageRequest",
                reply_message="BeverageRequestResponse",
                params=brew_pilot.espresso_parameters(),
            )
        )
        await sent.wait()
        for request_id, message in (
            ("p1234", "StatusService"),
            ("p1235", "BeverageRequestResponse"),
            ("p1234", "BeverageRequestResponse"),
        ):
            payload = {**_OK, "Message": message, "RequestId": request_id}
            responses.put_nowait(payload)
            await connection.receive()
            if request_id != "p1234" or message != "BeverageRequestResponse":
                assert not command.done()
        assert await command == payload
        assert len(frames) == 1
        assert frames[0]["ConnectionId"] == 42

    asyncio.run(verify())
