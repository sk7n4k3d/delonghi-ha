"""Issue #115 follow-up: warn when brewing starts before command pickup.

On 2026-12-29 (v1.9.21) a short brew began 12 s before the first LAN
poll that fetched the queued Long Coffee. The queued command cannot
explain that cycle, but nothing in the log said so — the reporter had
to reconstruct the poll timing by hand and asked for a warning. These
tests pin that warning: exactly once per queued episode, only while a
command is still waiting, and only on a Ready → brewing transition.
"""

import asyncio
import logging
from time import monotonic
from unittest.mock import MagicMock

from custom_components.delonghi_coffee.api import DeLonghiApi
from tests.test_coordinator import LAN_BREWING, LAN_READY, _make_coord, _make_lan_server

LAN_LOGGER = "custom_components.delonghi_coffee.lan"


def _coord(pending: bool):
    coord, _, api = _make_coord()
    coord.async_set_updated_data = MagicMock()
    api.parse_monitor_value = DeLonghiApi.parse_monitor_value
    server = _make_lan_server()
    server.has_pending = pending
    server.queue_depth = 1 if pending else 0
    coord._lan_server = server
    coord._lan_properties = {"d302_monitor": LAN_READY}
    coord._lan_monitor_received_at = monotonic()
    parsed = api.parse_monitor_value(LAN_READY)
    coord.data = {"machine_state": "Ready", "monitor_raw": parsed["monitor_raw"], "monitor_progress": 0}
    return coord


async def _push(coord, frame):
    coord._lan_monitor_received_at = monotonic()
    await coord._on_lan_property({"property": {"name": "d302_monitor", "value": frame}})


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and "still queued" in r.getMessage()]


def test_warns_when_brewing_starts_with_command_pending(caplog):
    async def scenario():
        coord = _coord(pending=True)
        with caplog.at_level(logging.WARNING, logger=LAN_LOGGER):
            await _push(coord, LAN_BREWING)
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert "queue_depth=1" in warnings[0].getMessage()

    asyncio.run(scenario())


def test_no_warning_without_pending_command(caplog):
    async def scenario():
        coord = _coord(pending=False)
        with caplog.at_level(logging.WARNING, logger=LAN_LOGGER):
            await _push(coord, LAN_BREWING)
        assert _warnings(caplog) == []

    asyncio.run(scenario())


def test_no_warning_for_ready_frame_with_pending_command(caplog):
    async def scenario():
        coord = _coord(pending=True)
        with caplog.at_level(logging.WARNING, logger=LAN_LOGGER):
            await _push(coord, LAN_READY)
        assert _warnings(caplog) == []

    asyncio.run(scenario())


def test_warns_once_per_episode_and_rearms_when_queue_drains(caplog):
    async def scenario():
        coord = _coord(pending=True)
        with caplog.at_level(logging.WARNING, logger=LAN_LOGGER):
            await _push(coord, LAN_BREWING)
            await _push(coord, LAN_READY)
            await _push(coord, LAN_BREWING)  # same episode: still pending
            assert len(_warnings(caplog)) == 1
            coord._lan_server.has_pending = False
            await _push(coord, LAN_READY)  # queue drained: re-arm
            coord._lan_server.has_pending = True
            coord._lan_server.queue_depth = 1
            await _push(coord, LAN_BREWING)  # new episode: warn again
            assert len(_warnings(caplog)) == 2

    asyncio.run(scenario())
