"""Regression coverage for the LAN brew queue TTL (issue #148).

A queued brew command must never be delivered stale: while the module
stalls (handshakes continue, command polls stop) the LAN queue is not
drained, and on v1.9.21 a brew queued at the start of a stall was still
delivered 6 h 13 later, when polling resumed. ``BrewReceipt`` now
expires after ``LAN_BREW_QUEUE_TTL_SECONDS`` and the poll handler drops
an expired command instead of serving it.
"""

import asyncio
import logging
from time import monotonic

import pytest

from custom_components.delonghi_coffee.const import LAN_BREW_QUEUE_TTL_SECONDS
from custom_components.delonghi_coffee.coordinator import BrewReceipt
from custom_components.delonghi_coffee.lan import build_command_payload, build_heartbeat_payload
from tests.test_lan import _HAS_AIOHTTP, _LAN_KEY, _make_session, _MockRequest


def _receipt(valid=None) -> BrewReceipt:
    return BrewReceipt(False, lambda _receipt: None, valid)


def _aged(receipt: BrewReceipt, seconds: float = LAN_BREW_QUEUE_TTL_SECONDS + 1) -> BrewReceipt:
    receipt.queued_at = monotonic() - seconds
    return receipt


def test_fresh_brew_without_guard_delivers():
    """The previously unconditional path (fresh brew, no retry guard)."""
    assert _receipt().should_deliver()


def test_fresh_brew_with_passing_guard_delivers():
    assert _receipt(lambda: True).should_deliver()


def test_fresh_brew_with_failing_guard_is_still_vetoed():
    assert not _receipt(lambda: False).should_deliver()


def test_expired_brew_without_guard_is_dropped():
    """Regression for #148: no guard must no longer mean unconditional."""
    assert not _aged(_receipt()).should_deliver()


def test_expired_brew_is_dropped_even_with_passing_guard():
    """Expiry wins over the retry guard — an old command is never sent."""
    assert not _aged(_receipt(lambda: True)).should_deliver()


def test_brew_at_the_ttl_boundary_still_delivers():
    receipt = _receipt()
    receipt.queued_at = monotonic() - (LAN_BREW_QUEUE_TTL_SECONDS - 1)
    assert receipt.should_deliver()


def test_expired_brew_logs_the_drop(caplog: pytest.LogCaptureFixture):
    receipt = _aged(_receipt())
    with caplog.at_level(logging.WARNING):
        assert not receipt.should_deliver()
    assert any("Dropping queued LAN brew command" in record.message for record in caplog.records)


def _make_server(monkeypatch: pytest.MonkeyPatch):
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(LanServerConfig(dsn="DSN", lan_key=_LAN_KEY, advertised_ip="127.0.0.1"))
    server._session = _make_session()
    received: list[str] = []
    monkeypatch.setattr(
        lan_module, "encrypt_app_to_device", lambda _session, payload: (received.append(payload) or "x", "y")
    )
    return server, received


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_fresh_brew_is_served_on_next_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Normal path: a fresh queued brew is delivered and fetched-marked."""
    server, received = _make_server(monkeypatch)
    data = {"properties": [{"property": {"value": "brew"}}]}

    async def run():
        receipt = _receipt()
        await server.enqueue_command(data, fetched=receipt)
        await server._handle_command_poll(_MockRequest())
        assert received == [build_command_payload(1, data)]
        assert receipt.is_set()
        assert not server.has_pending

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_expired_brew_is_never_served_on_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """A brew that waited out the TTL gets a heartbeat, not a delivery."""
    server, received = _make_server(monkeypatch)
    data = {"properties": [{"property": {"value": "brew"}}]}

    async def run():
        receipt = _aged(_receipt())
        await server.enqueue_command(data, fetched=receipt)
        await server._handle_command_poll(_MockRequest())
        assert received == [build_heartbeat_payload(1)]
        assert not receipt.is_set()
        assert not server.has_pending

    asyncio.run(run())
