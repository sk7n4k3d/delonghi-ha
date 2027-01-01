"""Regression coverage for the LAN-first cancel delivery (issue #159).

On DL-millcore (PrimaDonna Soul) the machine ignores the cancel pushed
through the cloud ``data_request``: in the field the cloud cancel echoed
back on the LAN socket in under a second, yet the drink kept pouring and
had to be stopped at the machine — twice. Brews already go LAN-first for
the same reason (issue #50); ``DeLonghiCoordinator.async_cancel_brew``
now routes the cancel the same way, with the historical cloud
``api.cancel_brew`` as fallback. The LAN queue carries the #148 TTL via
``QueuedCommandReceipt``, so a cancel the module never picks up is
dropped instead of landing minutes later on a different operation.

Update (1.9.22 field test): the module picked the both-shapes payload
up but the drink poured to 100%, so the cancel is now queued as a
single ``data_request`` property without the app_id tail.
"""

import asyncio
import base64
import logging
from time import monotonic
from unittest.mock import MagicMock

import pytest

from custom_components.delonghi_coffee.api import DeLonghiApi, DeLonghiApiError
from custom_components.delonghi_coffee.const import LAN_BREW_QUEUE_TTL_SECONDS
from custom_components.delonghi_coffee.coordinator import QueuedCommandReceipt
from custom_components.delonghi_coffee.lan import build_command_payload, build_heartbeat_payload
from tests.test_coordinator import _make_coord, _make_lan_server
from tests.test_lan import _HAS_AIOHTTP, _LAN_KEY, _make_session, _MockRequest

CANCEL_FRAME = bytes.fromhex("0d048ffffe")


def _run(coro):
    """Run a coroutine on a fresh loop.

    Unlike ``asyncio.get_event_loop()`` (used by older test modules),
    this survives full-suite ordering: once any earlier test has called
    ``asyncio.run()``, no current loop remains in the main thread and
    ``get_event_loop()`` raises instead of creating one.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _cancel_coord(alive: bool = True):
    """Coordinator on a mock API wired with the real frame/packet builders."""
    coord, _, api = _make_coord()
    api._cmd_property = "data_request"
    api.build_cancel_command = DeLonghiApi.build_cancel_command
    api._build_packet = DeLonghiApi._build_packet.__get__(api)  # noqa: SLF001
    api.cancel_brew = MagicMock(return_value=True)
    coord._lan_server = _make_lan_server(alive)
    return coord, api


class TestCancelLanRouting:
    def test_cancel_frame_bytes_are_the_historical_cloud_frame(self):
        """The LAN path must carry the exact frame cancel_brew always sent."""
        assert DeLonghiApi.build_cancel_command() == CANCEL_FRAME

    def test_cancel_queued_on_lan_single_shape_cloud_skipped(self):
        coord, api = _cancel_coord()
        assert _run(coord.async_cancel_brew()) is True
        server = coord._lan_server
        server.enqueue_command.assert_awaited_once()
        payload = server.enqueue_command.call_args.args[0]
        props = payload["properties"]
        # Field result on 1.9.22: the both-shapes payload was picked up
        # but ignored, so the cancel now goes as a single data_request
        # property without the app signature (issue #159, step 1).
        assert len(props) == 1
        prop = props[0]["property"]
        assert prop["name"] == "data_request"
        assert prop["dsn"] == "DSN-1"
        assert prop["base_type"] == "string"
        wire = base64.b64decode(prop["value"])
        assert len(wire) == len(CANCEL_FRAME) + 4  # + timestamp, no app_id
        assert wire.startswith(CANCEL_FRAME)
        api.cancel_brew.assert_not_called()
        api.send_command.assert_not_called()

    def test_cancel_queued_with_ttl_receipt(self):
        coord, _api = _cancel_coord()
        assert _run(coord.async_cancel_brew()) is True
        fetched = coord._lan_server.enqueue_command.call_args.kwargs["fetched"]
        assert isinstance(fetched, QueuedCommandReceipt)
        assert fetched.should_deliver()

    def test_cancel_single_shape_branch_also_guarded(self):
        """app_data_request (single packet shape) gets the TTL receipt too."""
        coord, api = _cancel_coord()
        api._cmd_property = "app_data_request"
        assert _run(coord.async_cancel_brew()) is True
        payload = coord._lan_server.enqueue_command.call_args.args[0]
        assert len(payload["properties"]) == 1
        assert payload["properties"][0]["property"]["name"] == "app_data_request"
        fetched = coord._lan_server.enqueue_command.call_args.kwargs["fetched"]
        assert isinstance(fetched, QueuedCommandReceipt)
        api.cancel_brew.assert_not_called()

    def test_send_command_lan_without_ttl_guard_keeps_bare_event(self):
        """Other non-brew callers keep the historical unguarded marker."""
        coord, _api = _cancel_coord()
        assert _run(coord.send_command_lan(b"\x0d\x07\x84")) is True
        fetched = coord._lan_server.enqueue_command.call_args.kwargs["fetched"]
        # None → enqueue_command creates the plain asyncio.Event itself.
        assert fetched is None


class TestCancelCloudFallback:
    """No usable LAN session → the historical cloud path, unchanged."""

    @pytest.mark.parametrize("kind", ["no_server", "no_session", "stale"])
    def test_cloud_fallback_when_lan_unavailable(self, kind):
        coord, api = _cancel_coord(alive=kind != "stale")
        if kind == "no_server":
            coord._lan_server = None
        elif kind == "no_session":
            coord._lan_server.session = None
        assert _run(coord.async_cancel_brew()) is True
        api.cancel_brew.assert_called_once_with("DSN-1")

    def test_cloud_result_is_propagated(self):
        coord, api = _cancel_coord()
        coord._lan_server = None
        api.cancel_brew = MagicMock(return_value=False)
        assert _run(coord.async_cancel_brew()) is False
        api.cancel_brew.assert_called_once_with("DSN-1")

    def test_cloud_error_propagates(self):
        coord, api = _cancel_coord()
        coord._lan_server = None
        api.cancel_brew = MagicMock(side_effect=DeLonghiApiError("nope"))
        with pytest.raises(DeLonghiApiError, match="nope"):
            _run(coord.async_cancel_brew())


class TestCancelQueueTtl:
    def test_fresh_receipt_delivers(self):
        assert QueuedCommandReceipt().should_deliver()

    def test_expired_receipt_is_dropped(self):
        receipt = QueuedCommandReceipt()
        receipt.queued_at = monotonic() - (LAN_BREW_QUEUE_TTL_SECONDS + 1)
        assert not receipt.should_deliver()

    def test_receipt_at_the_ttl_boundary_still_delivers(self):
        receipt = QueuedCommandReceipt()
        receipt.queued_at = monotonic() - (LAN_BREW_QUEUE_TTL_SECONDS - 1)
        assert receipt.should_deliver()

    def test_expired_receipt_logs_the_drop(self, caplog: pytest.LogCaptureFixture):
        receipt = QueuedCommandReceipt()
        receipt.queued_at = monotonic() - (LAN_BREW_QUEUE_TTL_SECONDS + 1)
        with caplog.at_level(logging.WARNING):
            assert not receipt.should_deliver()
        assert any("Dropping queued LAN command" in record.message for record in caplog.records)


def _real_server(monkeypatch: pytest.MonkeyPatch):
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(LanServerConfig(dsn="DSN-1", lan_key=_LAN_KEY, advertised_ip="127.0.0.1"))
    server._session = _make_session()
    server._last_activity = monotonic()
    received: list[str] = []
    monkeypatch.setattr(
        lan_module, "encrypt_app_to_device", lambda _session, payload: (received.append(payload) or "x", "y")
    )
    return server, received


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
class TestCancelEndToEnd:
    """Coordinator → real LAN queue → poll handler, both TTL outcomes."""

    def test_fresh_cancel_is_served_on_next_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server, received = _real_server(monkeypatch)
        coord, api = _cancel_coord()
        coord._lan_server = server

        async def run():
            assert await coord.async_cancel_brew() is True
            assert server.has_pending
            data, fetched = server._pending._queue[0]
            await server._handle_command_poll(_MockRequest())
            assert received == [build_command_payload(1, data)]
            assert fetched.is_set()
            assert not server.has_pending

        asyncio.run(run())
        api.cancel_brew.assert_not_called()

    def test_expired_cancel_is_never_served_on_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cancel that waited out the TTL gets a heartbeat, not a delivery."""
        server, received = _real_server(monkeypatch)
        coord, api = _cancel_coord()
        coord._lan_server = server

        async def run():
            assert await coord.async_cancel_brew() is True
            _data, fetched = server._pending._queue[0]
            fetched.queued_at = monotonic() - (LAN_BREW_QUEUE_TTL_SECONDS + 1)
            await server._handle_command_poll(_MockRequest())
            assert received == [build_heartbeat_payload(1)]
            assert not fetched.is_set()
            assert not server.has_pending

        asyncio.run(run())
        api.cancel_brew.assert_not_called()
