"""Regression coverage for the LAN poll-stall detector and the pending
age that bounds the monitor-recovery veto (issue #148, defects D1/D2).

D1: session liveness counted handshakes as activity, so while the
module stalled — handshakes continuing, command polls stopped — HA
considered the session healthy and the freeze lasted for hours.
``is_polling_alive`` ages on real data-plane use only (command polls
and datapoint pushes); a handshake merely opens one freshness window
for the new session's first poll.

D2: the monitor recovery refused to run while any command was queued,
and a frame the stalled module never collected vetoed every retry for
5 h 52. The queue now reports how long its oldest command has waited
(``pending_age``) so the coordinator can stop honouring the veto past
``LAN_PENDING_RECOVERY_BLOCK_SECONDS``.
"""

import asyncio

import pytest

from tests.test_lan import _HAS_AIOHTTP, _LAN_KEY, _make_handshake_body, _make_session, _MockRequest


def _make_server():
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-STALL",
        lan_key=_LAN_KEY,
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    return DeLonghiLanServer(config)


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshakes_alone_do_not_keep_polling_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """The #148 signature: handshakes continue, polls stop. Plain
    activity stays fresh (handshakes refresh it) while the poll clock
    must expire — later handshakes never renew its window."""
    from custom_components.delonghi_coffee import lan as lan_module

    server = _make_server()
    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        # The fresh handshake opens one window for the first poll.
        assert server.is_polling_alive(max_age=30.0) is True

        fake_clock[0] += 20.0  # module re-handshakes, still never polls
        await server._handle_handshake(_MockRequest(_make_handshake_body()))

        fake_clock[0] += 20.0  # 40 s since the window opened, 20 s since the last handshake
        assert server.is_session_alive(max_age=30.0) is True
        assert server.is_polling_alive(max_age=30.0) is False

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_command_polls_keep_polling_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regular command polls are real data-plane use: each one resets
    the poll clock, and the detector expires one window after the
    last poll."""
    from custom_components.delonghi_coffee import lan as lan_module

    server = _make_server()
    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))

        fake_clock[0] += 20.0
        await server._handle_command_poll(_MockRequest())
        assert server.last_poll_utc is not None

        fake_clock[0] += 20.0  # 40 s since handshake, only 20 s since the poll
        assert server.is_polling_alive(max_age=30.0) is True

        fake_clock[0] += 31.0  # polls stopped: the window lapses
        assert server.is_polling_alive(max_age=30.0) is False

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_polling_alive_requires_a_session() -> None:
    """No session (or a just-reset one) is never polling-alive."""
    server = _make_server()
    assert server.is_polling_alive(max_age=30.0) is False
    server._session = _make_session()
    server._record_poll_activity()
    assert server.is_polling_alive(max_age=30.0) is True
    server.reset_session()
    assert server.is_polling_alive(max_age=30.0) is False


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_real_poll_age_survives_reset_and_handshake(monkeypatch: pytest.MonkeyPatch) -> None:
    """2027-01-02 report: a 4 h 50 poll gap in which every reset +
    handshake re-seeded the freshness window, so poll_age read
    seconds-old and the monitor recovery claimed polling was healthy
    2,119 s after the last actual GET. The real poll clock must keep
    ageing across resets and handshakes; only a real poll restarts it."""
    from custom_components.delonghi_coffee import lan as lan_module

    server = _make_server()
    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        # A handshake alone is not a poll: no real age yet.
        assert server.real_poll_age() is None
        assert server.poll_age() is None

        await server._handle_command_poll(_MockRequest())
        assert server.real_poll_age() == 0.0
        real_stamp = server.last_real_poll_utc
        assert real_stamp is not None

        fake_clock[0] += 2119.0
        server.reset_session()
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        # The seeded window makes the new session polling-alive again,
        # but the real age — and its timestamp — are untouched.
        assert server.is_polling_alive(max_age=300.0) is True
        assert server.real_poll_age() == 2119.0
        assert server.poll_age() == 2119.0
        assert server.last_real_poll_utc == real_stamp

        await server._handle_command_poll(_MockRequest())
        assert server.real_poll_age() == 0.0

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_pending_age_tracks_oldest_queued_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """pending_age ages from the first enqueue into an empty queue,
    survives younger enqueues, and clears when the queue drains."""
    from custom_components.delonghi_coffee import lan as lan_module

    server = _make_server()
    server._session = _make_session()
    monkeypatch.setattr(lan_module, "encrypt_app_to_device", lambda _session, _payload: ("x", "y"))
    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        assert server.pending_age() is None

        await server.enqueue_command({"n": 1})
        assert server.pending_age() == 0.0

        fake_clock[0] += 50.0
        await server.enqueue_command({"n": 2})
        assert server.pending_age() == 50.0  # still the oldest command's wait

        await server._handle_command_poll(_MockRequest())  # fetches {"n": 1}
        assert server.has_pending
        assert server.pending_age() is not None

        await server._handle_command_poll(_MockRequest())  # fetches {"n": 2}
        assert not server.has_pending
        assert server.pending_age() is None

    asyncio.run(run())
