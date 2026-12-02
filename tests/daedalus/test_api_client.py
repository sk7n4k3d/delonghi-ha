"""Tests for the async DaedalusApi client.

Only the Gigya HTTP round-trip is network-tested here. The LAN WebSocket
path is exercised in integration tests (coordinator) because aiohttp's WS
server mock is heavier than this scope justifies.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web

from custom_components.delonghi_daedalus import api as daedalus_api
from custom_components.delonghi_daedalus.api import (
    DaedalusApi,
    DaedalusAuthError,
    DaedalusConnectionError,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _start_gigya(handlers: dict[str, callable]) -> tuple[web.AppRunner, str]:
    """Spin a localhost aiohttp server that stubs Gigya endpoints."""
    app = web.Application()
    for path, handler in handlers.items():
        app.router.add_post(path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}"


def test_lan_session_opens_and_enables_tcp_keepalive_when_supported(monkeypatch) -> None:
    async def _run() -> None:
        async def handler(_request: web.Request) -> web.Response:
            return web.Response(text="connected")

        keepalive_values = []
        open_socket = daedalus_api._lan_socket

        def track_socket(address):
            sock = open_socket(address)
            keepalive_values.append(bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)))
            return sock

        monkeypatch.setattr(daedalus_api, "_lan_socket", track_socket)
        runner, base = await _start_gigya({"/loopback": handler})
        api = DaedalusApi()
        try:
            async with api._get_lan_session().post(f"{base}/loopback") as response:
                assert await response.text() == "connected"
            if "socket_factory" in inspect.signature(aiohttp.TCPConnector).parameters:
                assert keepalive_values == [True]
            else:
                assert keepalive_values == []
        finally:
            await api.close()
            await runner.cleanup()

    asyncio.run(_run())


def test_login_roundtrip_returns_jwt() -> None:
    async def _run() -> None:
        async def login(request: web.Request) -> web.Response:
            body = await request.post()
            assert body["loginID"] == "user@example.com"
            assert body["password"] == "hunter2"
            # App-aligned format (#18): apiKey in the query string.
            assert request.query["apiKey"] == "4_mXSplGaqrFT0H88TAjqJuA"
            return web.json_response(
                {
                    "errorCode": 0,
                    "sessionInfo": {"sessionToken": "st", "sessionSecret": "ss"},
                    "UID": "uid-1",
                }
            )

        async def get_jwt(request: web.Request) -> web.Response:
            # With a sessionSecret captured at login, the app-aligned call
            # carries the session token as Bearer and the secret in the query.
            assert request.headers.get("Authorization") == "Bearer st"
            assert request.query["secret"] == "ss"
            return web.json_response({"errorCode": 0, "id_token": "jwt-abc"})

        runner, base = await _start_gigya({"/accounts.login": login, "/accounts.getJWT": get_jwt})
        try:
            api = DaedalusApi(gigya_base_url=base)
            session_token, session_secret, jwt = await api.login_and_get_jwt(
                email="user@example.com", password="hunter2"
            )
            assert session_token == "st"
            assert session_secret == "ss"
            assert jwt == "jwt-abc"
        finally:
            await api.close()
            await runner.cleanup()

    asyncio.run(_run())


def test_login_raises_auth_error_on_gigya_error_code() -> None:
    async def _run() -> None:
        async def login(request: web.Request) -> web.Response:
            return web.json_response({"errorCode": 403042, "errorMessage": "Invalid credentials"})

        runner, base = await _start_gigya({"/accounts.login": login})
        try:
            api = DaedalusApi(gigya_base_url=base)
            with pytest.raises(DaedalusAuthError):
                await api.login_and_get_jwt(email="u", password="p")
        finally:
            await api.close()
            await runner.cleanup()

    asyncio.run(_run())


def test_login_wraps_transport_errors() -> None:
    async def _run() -> None:
        api = DaedalusApi(gigya_base_url="http://127.0.0.1:1")  # closed port
        try:
            with pytest.raises(DaedalusConnectionError):
                await api.login_and_get_jwt(email="u", password="p")
        finally:
            await api.close()

    asyncio.run(_run())


def test_login_uses_custom_api_key_when_pool_is_eu_us() -> None:
    """EU_US accounts (Gigya SDK v3) need the alternate apiKey from the manifest."""

    async def _run() -> None:
        captured: dict[str, str] = {}

        async def login(request: web.Request) -> web.Response:
            captured["apiKey"] = str(request.query["apiKey"])
            return web.json_response(
                {
                    "errorCode": 0,
                    "sessionInfo": {"sessionToken": "st", "sessionSecret": "ss"},
                    "UID": "uid-1",
                }
            )

        async def get_jwt(request: web.Request) -> web.Response:
            return web.json_response({"errorCode": 0, "id_token": "jwt-abc"})

        runner, base = await _start_gigya({"/accounts.login": login, "/accounts.getJWT": get_jwt})
        try:
            api = DaedalusApi(gigya_base_url=base)
            eu_us_key = "3_e5qn7USZK-QtsIso1wCelqUKAK_IVEsYshRIssQ-X-k55haiZXmKWDHDRul2e5Y2"
            await api.login_and_get_jwt(email="u", password="p", api_key=eu_us_key)
            assert captured["apiKey"] == eu_us_key
        finally:
            await api.close()
            await runner.cleanup()

    asyncio.run(_run())


# -- H-daedalus-1 + H-daedalus-2 (audit 2026-05-08) --------------------------


def test_400093_message_includes_apikey_fingerprint() -> None:
    """When Gigya rejects an apiKey with errorCode 400093, the raised
    error must include the apiKey fingerprint (non-secret,
    public OAuth-client-id-equivalent) so a remote bug reporter can
    confirm whether their installed const matches the source-of-truth.
    Live ticket: Issue #18 (stivxgamer, Eletta Ultra)."""

    async def _run() -> None:
        async def login(request: web.Request) -> web.Response:
            return web.json_response({"errorCode": 400093, "errorMessage": "Invalid ApiKey parameter"})

        runner, base = await _start_gigya({"/accounts.login": login})
        try:
            api = DaedalusApi(gigya_base_url=base)
            with pytest.raises(DaedalusConnectionError) as excinfo:
                # Pass a known-truncated apiKey so the test asserts the
                # exact length the helper surfaces.
                await api.login_and_get_jwt(email="u", password="p", api_key="4_truncated")
        finally:
            await api.close()
            await runner.cleanup()

        msg = str(excinfo.value)
        assert "400093" in msg
        assert "len:11" in msg
        assert "sha1[:8]=" in msg

    asyncio.run(_run())


def _auth_ws(reply_data: str):
    """WS double answering the AUTH handshake with a fixed reply frame."""
    ws = MagicMock()
    ws.send_str = AsyncMock()
    ws.close = AsyncMock()
    ws.receive = AsyncMock(return_value=MagicMock(type=aiohttp.WSMsgType.TEXT, data=reply_data))
    return ws


@pytest.mark.parametrize(
    ("reply", "expected_error", "expected_text"),
    [
        # Proven rejection: parsed frame, Response != OK → auth error.
        ('{"Response":"ERROR","Reason":"invalid AuthToken"}', DaedalusAuthError, "handshake rejected"),
        # Malformed / anomalous replies: NOT proof of an auth problem →
        # transient (audit 2026-11-05). The old code mapped ALL of these to
        # DaedalusAuthError, so a booting machine locked the config entry
        # behind a password re-prompt with no auto-heal.
        ("not-json-at-all", DaedalusConnectionError, "malformed reply"),
        ("[1,2,3]", DaedalusConnectionError, "malformed reply"),
        ('{"Response":"OK"}', DaedalusConnectionError, "malformed reply"),
    ],
)
def test_connect_lan_separates_proven_rejection_from_malformed_reply(reply, expected_error, expected_text) -> None:
    """Audit 2026-11-05 (M2): only an explicit Response != OK rejection may
    raise DaedalusAuthError — malformed frames stay transient."""

    async def _run() -> None:
        api = DaedalusApi()
        try:
            ws = _auth_ws(reply)
            session = MagicMock()
            session.ws_connect = AsyncMock(return_value=ws)
            with (
                patch.object(api, "_get_lan_session", return_value=session),
                pytest.raises(expected_error, match=expected_text),
            ):
                await api.connect_lan(host="192.168.1.42", fingerprint="ab" * 32, serial_number="SN1", jwt="eyJ.eyJ.x")
            assert session.ws_connect.await_args.kwargs["heartbeat"] is None
            ws.close.assert_awaited()
        finally:
            await api.close()

    asyncio.run(_run())


def test_send_command_raises_daedalus_error_on_reserved_param_key() -> None:
    """H-daedalus-1: build_command_frame guards against caller-supplied
    params overriding Message/ConnectionId/RequestId. send_command must
    surface that as DaedalusError (caller bug, not transport failure),
    so a future service handler can distinguish wire-format violations
    from network blips.
    """
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.delonghi_daedalus.api import DaedalusError, DaedalusLanConnection

    async def _run() -> None:
        ws = MagicMock()
        ws.send_str = AsyncMock()
        conn = DaedalusLanConnection(ws=ws, connection_id=1)
        with pytest.raises(DaedalusError, match="LAN command frame build rejected"):
            # ``Message`` is a reserved key — caller cannot override it.
            await conn.send_command(message="Brew", params={"Message": "Hijack"})
        # And the malformed call must NOT have hit the WebSocket.
        ws.send_str.assert_not_called()

    asyncio.run(_run())


def test_connect_lan_transport_error_does_not_raise_auth_error() -> None:
    """H-daedalus-2: a network-level failure during the AUTH handshake
    (TLS abort, peer reset, read timeout) must surface as
    ``DaedalusConnectionError`` — NOT ``DaedalusAuthError`` — so the
    coordinator does not interpret it as "JWT stale, refresh via Gigya".
    Earlier behaviour turned a flaky Wi-Fi link into an unbounded Gigya
    refresh storm.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.delonghi_daedalus.api import DaedalusConnectionError

    async def _run() -> None:
        api = DaedalusApi()
        try:
            ws = MagicMock()
            ws.send_str = AsyncMock(side_effect=aiohttp.ClientConnectionError("peer reset"))
            ws.close = AsyncMock()

            session = MagicMock()
            session.ws_connect = AsyncMock(return_value=ws)
            with patch.object(api, "_get_lan_session", return_value=session):
                with pytest.raises(DaedalusConnectionError, match="transport failed"):
                    await api.connect_lan(
                        host="192.168.1.42", fingerprint="ab" * 32, serial_number="SN1", jwt="eyJ.eyJ.x"
                    )
                ws.close.assert_awaited()
        finally:
            await api.close()

    asyncio.run(_run())
