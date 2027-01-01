"""Unit tests for the cremalink-compatible LAN crypto + helpers.

These tests act as regression anchors for the key derivation formula and
the exact wire format. If anyone touches derive_session, build_*_payload,
or the IV rotation, they have to update these vectors (or justify why).
"""

from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import json
import os

import pytest

from custom_components.delonghi_coffee.lan import (
    LanCryptoError,
    LanSession,
    _aes_decrypt,
    _aes_encrypt,
    _pad_zero,
    _rotate_iv_from_ciphertext,
    _unpad_zero,
    build_command_payload,
    build_heartbeat_payload,
    decrypt_device_to_app,
    derive_session,
    encrypt_app_to_device,
    sign_payload,
    verify_signature,
)

# ─────────────────────────────────────────────────────────────────────────
# Fixture values — deterministic so a single change to derive_session()
# flips multiple tests at once.
# ─────────────────────────────────────────────────────────────────────────

_LAN_KEY = "0123456789abcdef0123456789abcdef"
_R1 = "rnd_one_0001"
_R2 = "rnd_two_0002"
_T1 = 1700000000
_T2 = 1700000001


def _make_session() -> LanSession:
    return derive_session(_LAN_KEY, _R1, _R2, _T1, _T2)


def _nested_hmac(key: bytes, parts: bytes) -> bytes:
    """Spec reference — H(k, H(k, m) || m). Mirrors cremalink precisely."""
    inner = _hmac.new(key, parts, hashlib.sha256).digest()
    return _hmac.new(key, inner + parts, hashlib.sha256).digest()


# ─────────────────────────────────────────────────────────────────────────
# Zero padding.
# ─────────────────────────────────────────────────────────────────────────


def test_pad_zero_always_adds_at_least_one_byte() -> None:
    # 16-byte input must still be padded (otherwise we can't distinguish
    # "plaintext was already a multiple" from "plaintext ends in \x00").
    assert len(_pad_zero(b"a" * 16)) == 32
    assert len(_pad_zero(b"")) == 16


def test_pad_zero_rounds_up_to_block() -> None:
    assert len(_pad_zero(b"abc")) == 16
    assert len(_pad_zero(b"a" * 17)) == 32


def test_unpad_zero_strips_trailing_nulls() -> None:
    assert _unpad_zero(b"hello\x00\x00\x00") == b"hello"
    assert _unpad_zero(b"hello") == b"hello"
    assert _unpad_zero(b"\x00" * 16) == b""


# ─────────────────────────────────────────────────────────────────────────
# derive_session — structural + deterministic + formula-matching.
# ─────────────────────────────────────────────────────────────────────────


def test_derive_session_returns_correct_key_sizes() -> None:
    s = _make_session()
    # cremalink keeps the full 32-byte HMAC digest as the crypto key,
    # which makes this effectively AES-256-CBC.
    assert len(s.app_sign_key) == 32
    assert len(s.app_crypto_key) == 32
    assert len(s.dev_crypto_key) == 32
    # IV seeds are truncated to the AES block size.
    assert len(s.app_iv) == 16
    assert len(s.dev_iv) == 16
    # Metadata round-trips through the dataclass.
    assert s.random_1 == _R1
    assert s.random_2 == _R2
    assert s.time_1 == _T1
    assert s.time_2 == _T2


def test_derive_session_is_deterministic() -> None:
    a = _make_session()
    b = _make_session()
    assert a.app_sign_key == b.app_sign_key
    assert a.app_crypto_key == b.app_crypto_key
    assert a.dev_crypto_key == b.dev_crypto_key
    assert a.app_iv == b.app_iv
    assert a.dev_iv == b.dev_iv


def test_derive_session_roles_are_distinct() -> None:
    """Every tag byte (0x30, 0x31, 0x32) must produce a distinct key."""
    s = _make_session()
    assert s.app_sign_key != s.app_crypto_key
    assert s.app_sign_key[:16] != s.app_iv
    assert s.app_crypto_key != s.dev_crypto_key
    assert s.app_iv != s.dev_iv


def test_derive_session_matches_nested_hmac_spec_app_branch() -> None:
    """app_crypto_key must equal H(k, H(k, r1+r2+t1+t2+0x31) || ...)."""
    s = _make_session()
    key = _LAN_KEY.encode("utf-8")
    parts = _R1.encode("utf-8") + _R2.encode("utf-8") + str(_T1).encode("utf-8") + str(_T2).encode("utf-8") + b"\x31"
    assert s.app_crypto_key == _nested_hmac(key, parts)


def test_derive_session_matches_nested_hmac_spec_sign_tag() -> None:
    """Sign key uses tag 0x30 (not 0x31 or 0x32)."""
    s = _make_session()
    key = _LAN_KEY.encode("utf-8")
    parts = _R1.encode("utf-8") + _R2.encode("utf-8") + str(_T1).encode("utf-8") + str(_T2).encode("utf-8") + b"\x30"
    assert s.app_sign_key == _nested_hmac(key, parts)


def test_derive_session_matches_nested_hmac_spec_iv_seed() -> None:
    """IV seed is the nested HMAC with tag 0x32, truncated to 16 bytes."""
    s = _make_session()
    key = _LAN_KEY.encode("utf-8")
    parts = _R1.encode("utf-8") + _R2.encode("utf-8") + str(_T1).encode("utf-8") + str(_T2).encode("utf-8") + b"\x32"
    expected = _nested_hmac(key, parts)[:16]
    assert s.app_iv == expected


def test_derive_session_device_branch_reverses_inputs() -> None:
    """dev_* derivation uses r2+r1+t2+t1 (reversed) per cremalink spec."""
    s = _make_session()
    key = _LAN_KEY.encode("utf-8")
    parts = _R2.encode("utf-8") + _R1.encode("utf-8") + str(_T2).encode("utf-8") + str(_T1).encode("utf-8") + b"\x31"
    assert s.dev_crypto_key == _nested_hmac(key, parts)


def test_derive_session_flipping_inputs_swaps_app_and_dev_branches() -> None:
    """Feeding swapped randoms mirrors the roles — app becomes dev."""
    a = _make_session()
    b = derive_session(_LAN_KEY, _R2, _R1, _T2, _T1)
    assert a.app_crypto_key == b.dev_crypto_key
    assert a.dev_crypto_key == b.app_crypto_key
    assert a.app_iv == b.dev_iv
    assert a.dev_iv == b.app_iv


def test_derive_session_rejects_empty_inputs() -> None:
    with pytest.raises(LanCryptoError, match="lan_key"):
        derive_session("", _R1, _R2, _T1, _T2)
    with pytest.raises(LanCryptoError, match="random_1"):
        derive_session(_LAN_KEY, "", _R2, _T1, _T2)
    with pytest.raises(LanCryptoError, match="random_2"):
        derive_session(_LAN_KEY, _R1, "", _T1, _T2)


# ─────────────────────────────────────────────────────────────────────────
# AES round trip with zero padding.
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "plaintext",
    [
        "",  # empty
        "hello world",
        "a" * 15,  # pre-block
        "a" * 16,  # block boundary — zero padding MUST add a full block
        "a" * 17,  # post-block
        '{"seq_no":"1","data":{}}',  # heartbeat-shape
        "x" * 1024,  # large
    ],
)
def test_aes_round_trip(plaintext: str) -> None:
    """AES-256-CBC + zero pad round-trips for non-null-terminated strings."""
    key = os.urandom(32)
    iv = os.urandom(16)
    enc = _aes_encrypt(plaintext, key, iv)
    # Result is valid base64.
    base64.b64decode(enc)
    recovered = _aes_decrypt(enc, key, iv)
    assert recovered.decode("utf-8") == plaintext


def test_aes_decrypt_with_wrong_key_produces_different_bytes() -> None:
    """Zero padding is lenient: wrong key won't necessarily raise, but the
    plaintext definitely won't match."""
    key1 = os.urandom(32)
    key2 = os.urandom(32)
    iv = os.urandom(16)
    enc = _aes_encrypt("secret command", key1, iv)
    recovered = _aes_decrypt(enc, key2, iv)
    assert recovered != b"secret command"


# ─────────────────────────────────────────────────────────────────────────
# IV chain — next IV = last 16 bytes of ciphertext.
# ─────────────────────────────────────────────────────────────────────────


def test_rotate_iv_is_last_16_bytes_of_raw_ciphertext() -> None:
    key = os.urandom(32)
    iv = os.urandom(16)
    enc = _aes_encrypt("hello world this is a longer message", key, iv)
    next_iv = _rotate_iv_from_ciphertext(enc)
    assert len(next_iv) == 16
    assert next_iv == base64.b64decode(enc)[-16:]


def test_encrypt_app_to_device_advances_iv_chain() -> None:
    s = _make_session()
    before = s.app_iv
    encrypt_app_to_device(s, "first payload")
    mid = s.app_iv
    assert mid != before
    encrypt_app_to_device(s, "second payload")
    assert s.app_iv != mid


def test_encrypt_twice_with_same_plaintext_yields_different_ciphertexts() -> None:
    """IV rotation means identical payloads MUST produce different outputs
    on consecutive calls — this is the whole point of an IV chain."""
    s = _make_session()
    enc_a, _ = encrypt_app_to_device(s, "same payload")
    enc_b, _ = encrypt_app_to_device(s, "same payload")
    assert enc_a != enc_b


# ─────────────────────────────────────────────────────────────────────────
# Signing — over the plaintext, not the ciphertext.
# ─────────────────────────────────────────────────────────────────────────


def test_sign_and_verify_round_trip() -> None:
    s = _make_session()
    sig = sign_payload(s.app_sign_key, "command bytes")
    assert verify_signature(s.app_sign_key, "command bytes", sig)


def test_sign_is_over_plaintext_not_ciphertext() -> None:
    """Two different ciphertexts of the same plaintext share a signature."""
    s = _make_session()
    enc_a, sig_a = encrypt_app_to_device(s, "payload")
    enc_b, sig_b = encrypt_app_to_device(s, "payload")
    assert enc_a != enc_b  # IV advanced
    assert sig_a == sig_b  # but the signature is over the plaintext


def test_verify_rejects_tampered_payload() -> None:
    s = _make_session()
    sig = sign_payload(s.app_sign_key, "original")
    assert not verify_signature(s.app_sign_key, "tampered", sig)


def test_verify_rejects_tampered_signature() -> None:
    s = _make_session()
    good = sign_payload(s.app_sign_key, "payload")
    bad = base64.b64encode(b"\x00" * 32).decode()
    assert good != bad
    assert not verify_signature(s.app_sign_key, "payload", bad)


def test_verify_tolerates_garbage_signature() -> None:
    s = _make_session()
    assert not verify_signature(s.app_sign_key, "payload", "not_base64!@#")
    assert not verify_signature(s.app_sign_key, "payload", "")


# ─────────────────────────────────────────────────────────────────────────
# Envelope round trip — full app → device / device → app simulation.
# ─────────────────────────────────────────────────────────────────────────


def _sync_dev_with_app(rx: LanSession, tx: LanSession) -> None:
    """Make rx's dev channel talk to tx's app channel.

    In the wild, the coffee machine derives its own dev keys that match
    the server's app keys by symmetry. For a unit test we just borrow the
    opposite-side keys from the tx session.
    """
    rx.dev_crypto_key = tx.app_crypto_key
    rx.dev_iv = tx.app_iv


def test_app_to_device_round_trip_via_matching_session() -> None:
    tx = _make_session()
    rx = _make_session()
    _sync_dev_with_app(rx, tx)

    payload = '{"seq_no":"1","data":{"cmd":"0d07840f0201"}}'
    enc, sig = encrypt_app_to_device(tx, payload)
    plaintext = decrypt_device_to_app(rx, enc)
    assert plaintext.decode("utf-8") == payload
    assert verify_signature(tx.app_sign_key, payload, sig)


def test_envelope_chain_stays_synced_over_multiple_messages() -> None:
    tx = _make_session()
    rx = _make_session()
    _sync_dev_with_app(rx, tx)

    for i in range(5):
        payload = f'{{"seq_no":"{i}","data":{{"step":{i}}}}}'
        enc, _ = encrypt_app_to_device(tx, payload)
        got = decrypt_device_to_app(rx, enc)
        assert got.decode("utf-8") == payload
        assert tx.app_iv == rx.dev_iv  # both sides walk the same IV chain


# ─────────────────────────────────────────────────────────────────────────
# Payload formatting helpers — exact wire format (no spaces, str seq_no).
# ─────────────────────────────────────────────────────────────────────────


def test_build_heartbeat_payload_is_compact_json() -> None:
    assert build_heartbeat_payload(7) == '{"seq_no":"7","data":{}}'


def test_build_command_payload_is_compact_json() -> None:
    out = build_command_payload(3, {"cmd": "brew"})
    assert out == '{"seq_no":"3","data":{"cmd":"brew"}}'


def test_payloads_parse_back_with_stringified_seq() -> None:
    hb = json.loads(build_heartbeat_payload(42))
    assert hb["seq_no"] == "42"
    assert hb["data"] == {}
    cmd = json.loads(build_command_payload(1, {"x": 1}))
    assert cmd["data"] == {"x": 1}
    assert cmd["seq_no"] == "1"  # stringified on the wire


# ─────────────────────────────────────────────────────────────────────────
# run_lan_diagnostic — in-process end-to-end check. Mocks are not needed
# because the helper spins its own loopback server.
# ─────────────────────────────────────────────────────────────────────────


import asyncio  # noqa: E402

from custom_components.delonghi_coffee.lan import (  # noqa: E402
    LanDiagnosticResult,
    run_lan_diagnostic,
)

_HAS_AIOHTTP = False
try:
    import aiohttp  # noqa: F401

    _HAS_AIOHTTP = True
except ImportError:
    pass


def test_run_lan_diagnostic_missing_key_fails_gracefully() -> None:
    """No lan_key → diagnostic stops at cloud_config without raising."""
    result = asyncio.run(run_lan_diagnostic(lan_key=None, lan_ip="10.0.0.1", dsn="DSN-NOKEY"))
    assert isinstance(result, LanDiagnosticResult)
    assert result.success is False
    assert result.stage == "cloud_config"
    assert "lan_key" in result.reason
    assert result.details["dsn"] == "DSN-NOKEY"


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_run_lan_diagnostic_full_pipeline_success() -> None:
    """Crypto + handshake + encrypt + decrypt all the way through."""
    result = asyncio.run(
        run_lan_diagnostic(
            lan_key="0123456789abcdef0123456789abcdef",
            lan_ip="127.0.0.1",
            dsn="DSN-OK",
        )
    )
    assert result.success is True, result.summary()
    assert result.stage == "teardown"
    assert result.details["lan_key_present"] is True
    assert result.details["diagnostic_port"] > 0


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_run_lan_diagnostic_never_raises_on_unexpected_error(monkeypatch) -> None:
    """Every error path should be caught and returned as a result."""
    from custom_components.delonghi_coffee import lan as lan_module

    def _boom(*_args, **_kwargs):  # noqa: ANN202
        raise RuntimeError("simulated server boot failure")

    # Force server startup to explode — the helper must still return.
    monkeypatch.setattr(lan_module, "DeLonghiLanServer", _boom)
    result = asyncio.run(
        run_lan_diagnostic(
            lan_key="0123456789abcdef0123456789abcdef",
            lan_ip="127.0.0.1",
            dsn="DSN-BOOM",
        )
    )
    assert isinstance(result, LanDiagnosticResult)
    assert result.success is False
    assert result.stage == "server_start"
    assert "simulated server boot failure" in result.reason


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_run_lan_diagnostic_hard_timeout() -> None:
    """A wedged stage must not hang the button — timeout returns cleanly."""
    from custom_components.delonghi_coffee import lan as lan_module

    original_start = lan_module.DeLonghiLanServer.start

    async def _slow_start(self):
        await original_start(self)
        # Simulate something catastrophic mid-pipeline. The outer
        # asyncio.timeout should abort us.
        await asyncio.sleep(30)

    with patch.object(lan_module.DeLonghiLanServer, "start", _slow_start):
        result = asyncio.run(
            run_lan_diagnostic(
                lan_key="0123456789abcdef0123456789abcdef",
                lan_ip="127.0.0.1",
                dsn="DSN-HANG",
                total_timeout=0.2,
            )
        )
    assert result.success is False
    assert "timeout" in result.reason.lower()
    # Teardown must still fire even on timeout so the port is released.
    assert result.details.get("teardown_ok") is True


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_run_lan_diagnostic_reports_teardown_failure(monkeypatch) -> None:
    """A broken server.stop surfaces in result.details instead of being silent."""
    from custom_components.delonghi_coffee import lan as lan_module

    original_stop = lan_module.DeLonghiLanServer.stop

    async def _bad_stop(self):
        await original_stop(self)
        raise RuntimeError("simulated teardown failure")

    with patch.object(lan_module.DeLonghiLanServer, "stop", _bad_stop):
        result = asyncio.run(
            run_lan_diagnostic(
                lan_key="0123456789abcdef0123456789abcdef",
                lan_ip="127.0.0.1",
                dsn="DSN-TDOWN",
            )
        )
    # Happy path completes; only the teardown fails.
    assert result.success is True
    assert result.details.get("teardown_ok") is False
    assert "simulated teardown failure" in result.details.get("teardown_error", "")


# ─────────────────────────────────────────────────────────────────────────
# Coordinator LAN integration — verify startup logic and property callback.
# ─────────────────────────────────────────────────────────────────────────

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

from custom_components.delonghi_coffee.coordinator import DeLonghiCoordinator  # noqa: E402


def _make_coordinator(lan_config: dict | None = None) -> DeLonghiCoordinator:
    """Build a coordinator with mocked HA and API, injecting lan_config."""
    hass = MagicMock()
    api = MagicMock()
    coord = DeLonghiCoordinator(hass, api, dsn="DSN-TEST")
    # Stub HA's async_set_updated_data (not present in test mock base)
    coord.async_set_updated_data = MagicMock()
    if lan_config is not None:
        coord._lan_config = lan_config
    return coord


class TestCoordinatorLanStartup:
    """Verify _try_start_lan conditions."""

    @pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
    def test_lan_starts_when_enabled_with_key_and_ip(self) -> None:
        coord = _make_coordinator(
            {"lan_enabled": True, "lanip_key": "abcdef1234567890abcdef1234567890", "lan_ip": "192.168.1.100"}
        )

        with (
            patch.object(DeLonghiCoordinator, "_get_local_ip", return_value="192.168.1.50"),
            patch("custom_components.delonghi_coffee.coordinator.DeLonghiLanServer") as mock_server_cls,
            patch("custom_components.delonghi_coffee.coordinator.register_with_device", new_callable=AsyncMock),
        ):
            mock_server = MagicMock()
            mock_server.start = AsyncMock()
            mock_server.port = 10280
            mock_server_cls.return_value = mock_server

            asyncio.run(coord._try_start_lan())

            mock_server_cls.assert_called_once()
            mock_server.start.assert_awaited_once()
            assert coord._lan_server is mock_server
            # Issue #50: a bare 2xx on local_reg must NOT mark LAN active —
            # only a real key exchange does. The mock server has no session.
            assert coord._lan_active is False
            assert coord._lan_start_attempted is True

    def test_lan_does_not_start_when_disabled(self) -> None:
        coord = _make_coordinator(
            {"lan_enabled": False, "lanip_key": "abcdef1234567890abcdef1234567890", "lan_ip": "192.168.1.100"}
        )

        with patch("custom_components.delonghi_coffee.coordinator.DeLonghiLanServer") as mock_cls:
            asyncio.run(coord._try_start_lan())
            mock_cls.assert_not_called()
            assert coord._lan_server is None
            assert coord._lan_active is False
            assert coord._lan_start_attempted is True

    def test_lan_does_not_start_when_key_missing(self) -> None:
        coord = _make_coordinator({"lan_enabled": True, "lanip_key": "", "lan_ip": "192.168.1.100"})

        with patch("custom_components.delonghi_coffee.coordinator.DeLonghiLanServer") as mock_cls:
            asyncio.run(coord._try_start_lan())
            mock_cls.assert_not_called()
            assert coord._lan_server is None

    def test_lan_does_not_start_when_ip_missing(self) -> None:
        coord = _make_coordinator({"lan_enabled": True, "lanip_key": "abcdef1234567890abcdef1234567890", "lan_ip": ""})

        with patch("custom_components.delonghi_coffee.coordinator.DeLonghiLanServer") as mock_cls:
            asyncio.run(coord._try_start_lan())
            mock_cls.assert_not_called()

    def test_lan_does_not_start_when_no_local_ip(self) -> None:
        coord = _make_coordinator(
            {"lan_enabled": True, "lanip_key": "abcdef1234567890abcdef1234567890", "lan_ip": "192.168.1.100"}
        )

        with (
            patch.object(DeLonghiCoordinator, "_get_local_ip", return_value=None),
            patch("custom_components.delonghi_coffee.coordinator.DeLonghiLanServer") as mock_cls,
        ):
            asyncio.run(coord._try_start_lan())
            mock_cls.assert_not_called()


class TestCoordinatorLanPropertyCallback:
    """Verify _on_lan_property caching."""

    def test_property_cached_with_name_and_value(self) -> None:
        coord = _make_coordinator()
        coord.data = {"status": "RUN"}
        data = {"property": {"name": "d302_monitor", "value": "0d1784cafebabe"}}

        asyncio.run(coord._on_lan_property(data))

        assert coord._lan_properties["d302_monitor"] == "0d1784cafebabe"

    def test_property_callback_handles_missing_property_key(self) -> None:
        coord = _make_coordinator()
        coord.data = {"status": "RUN"}
        data = {"seq_no": "1", "data": {}}

        asyncio.run(coord._on_lan_property(data))
        assert coord._lan_properties == {}

    def test_property_callback_handles_empty_data(self) -> None:
        coord = _make_coordinator()
        coord.data = {}

        asyncio.run(coord._on_lan_property({}))
        assert coord._lan_properties == {}

    def test_property_array_shape_is_cached(self) -> None:
        coord = _make_coordinator()
        coord.data = {"status": "RUN"}
        data = {
            "seq_no": "17",
            "data": {},
            "properties": [
                {"property": {"name": "d302_monitor", "value": "AAA="}},
                {"property": {"name": "d701_tot_bev_b", "value": 42}},
            ],
        }

        asyncio.run(coord._on_lan_property(data))

        assert coord._lan_properties["d302_monitor"] == "AAA="
        assert coord._lan_properties["d701_tot_bev_b"] == 42

    def test_command_echo_is_not_cached(self) -> None:
        """Issue #115: inbound data_request echoes are dropped, not cached."""
        coord = _make_coordinator()
        coord.data = {"status": "RUN"}
        data = {
            "properties": [
                {"property": {"name": "data_request", "value": "stale-brew-command"}},
                {"property": {"name": "app_data_request", "value": "stale-brew-command"}},
                {"property": {"name": "d701_tot_bev_b", "value": 42}},
            ],
        }

        asyncio.run(coord._on_lan_property(data))

        assert "data_request" not in coord._lan_properties
        assert "app_data_request" not in coord._lan_properties
        assert coord._lan_properties["d701_tot_bev_b"] == 42


class TestCoordinatorSendCommandLan:
    """Verify send_command_lan enqueues via LAN when session active."""

    def test_returns_false_when_no_server(self) -> None:
        coord = _make_coordinator()
        assert asyncio.run(coord.send_command_lan(b"\x0d\x07\x84")) is False

    def test_returns_false_when_no_session(self) -> None:
        coord = _make_coordinator()
        coord._lan_server = MagicMock()
        coord._lan_server.session = None
        assert asyncio.run(coord.send_command_lan(b"\x0d\x07\x84")) is False

    def test_returns_false_when_session_stale(self) -> None:
        """A session the device stopped polling must not be trusted forever.

        Without a freshness check, ``send_command_lan`` reports success as
        soon as *any* handshake ever completed — even if the device has been
        silent for hours (WiFi drop, reboot onto a new IP, etc.). The
        command gets queued into a LAN server nobody is polling and the
        cloud fallback in switch.py never fires, so the machine never
        receives it (issue #23 candidate root cause on PrimaDonna Soul).
        """
        coord = _make_coordinator()
        server = MagicMock()
        server.session = MagicMock()
        server.is_session_alive = MagicMock(return_value=False)
        coord._lan_server = server

        assert asyncio.run(coord.send_command_lan(b"\x0d\x07\x84")) is False
        server.enqueue_command.assert_not_called()

    def test_enqueues_when_session_active(self) -> None:
        coord = _make_coordinator()
        coord.api._cmd_property = "data_request"
        coord.api._build_packet = MagicMock(return_value="b64packet==")
        server = MagicMock()
        server.session = MagicMock()
        server.enqueue_command = AsyncMock()
        coord._lan_server = server

        ok = asyncio.run(coord.send_command_lan(b"\x0d\x07\x84\x0f\x02\x01\x55\x12"))

        assert ok is True
        # data_request family queues BOTH packet shapes (issues #10/#34:
        # two millcore firmwares act on opposite shapes).
        assert coord.api._build_packet.call_count == 2
        call_flags = {c.kwargs["include_app_id"] for c in coord.api._build_packet.call_args_list}
        assert call_flags == {False, True}
        server.enqueue_command.assert_awaited_once()
        payload = server.enqueue_command.call_args.args[0]
        assert len(payload["properties"]) == 2
        for prop_entry in payload["properties"]:
            prop = prop_entry["property"]
            assert prop["name"] == "data_request"
            assert prop["dsn"] == "DSN-TEST"
            assert prop["value"] == "b64packet=="
        assert prop["base_type"] == "string"

    def test_brew_opcode_uses_one_packet_shape_without_brew_flag(self) -> None:
        """A non-idempotent brew frame must never be bundled in both shapes."""
        coord = _make_coordinator()
        coord.api._cmd_property = "data_request"
        coord.api._build_packet = MagicMock(return_value="b64packet==")
        server = MagicMock()
        server.session = MagicMock()
        server.enqueue_command = AsyncMock()
        coord._lan_server = server

        # Match the reported PrimaDonna hot-water command shape.
        brew_cmd = bytes.fromhex("0d0f83f010010f00391b012701065458")
        assert asyncio.run(coord.send_command_lan(brew_cmd)) is True

        coord.api._build_packet.assert_called_once_with(brew_cmd, include_app_id=False)
        payload = server.enqueue_command.call_args.args[0]
        assert len(payload["properties"]) == 1

    def test_uses_app_data_request_for_striker(self) -> None:
        coord = _make_coordinator()
        coord.api._cmd_property = "app_data_request"
        coord.api._build_packet = MagicMock(return_value="b64==")
        server = MagicMock()
        server.session = MagicMock()
        server.enqueue_command = AsyncMock()
        coord._lan_server = server

        asyncio.run(coord.send_command_lan(b"\x0d\x07\x84"))

        assert coord.api._build_packet.call_args.kwargs == {"include_app_id": True}
        payload = server.enqueue_command.call_args.args[0]
        assert payload["properties"][0]["property"]["name"] == "app_data_request"


class TestCoordinatorGetLocalIp:
    """Verify _get_local_ip helper."""

    def test_returns_string_for_reachable_ip(self) -> None:
        # 127.0.0.1 is always reachable
        result = DeLonghiCoordinator._get_local_ip("127.0.0.1")
        assert result is not None
        assert isinstance(result, str)

    def test_returns_none_for_invalid_ip(self) -> None:
        result = DeLonghiCoordinator._get_local_ip("not_an_ip_address")
        assert result is None


class TestCoordinatorStopLan:
    """Verify async_stop_lan cleanup."""

    def test_stop_lan_calls_server_stop(self) -> None:
        coord = _make_coordinator()
        mock_server = MagicMock()
        mock_server.stop = AsyncMock()
        coord._lan_server = mock_server
        coord._lan_active = True

        asyncio.run(coord.async_stop_lan())

        mock_server.stop.assert_awaited_once()
        assert coord._lan_server is None
        assert coord._lan_active is False

    def test_stop_lan_noop_when_no_server(self) -> None:
        coord = _make_coordinator()
        # Should not raise
        asyncio.run(coord.async_stop_lan())


# ─────────────────────────────────────────────────────────────────────────
# Concurrency — handshake vs poll races. If these start flaking, somebody
# dropped the lock in _handle_handshake or _handle_command_poll.
# ─────────────────────────────────────────────────────────────────────────


class _MockRequest:
    """Minimal stand-in for aiohttp.web.Request."""

    def __init__(self, body: dict | None = None, remote: str = "192.168.1.42", method: str = "POST") -> None:
        self._body = body or {}
        self.remote = remote
        self.method = method

    async def json(self):
        return self._body


def _make_handshake_body(time_1: int | None = None) -> dict:
    random_1 = base64.b64encode(os.urandom(12)).decode("utf-8").rstrip("=")
    # Use wall-clock for time_1 so anti-replay skew checks don't reject.
    if time_1 is None:
        import time as _time

        time_1 = int(_time.time())
    return {"key_exchange": {"random_1": random_1, "time_1": time_1}}


# ─────────────────────────────────────────────────────────────────────────
# Session freshness — a session must expire if the device stops polling.
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_session_fresh_immediately_after_handshake() -> None:
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-FRESH",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        assert server.last_activity_utc is not None
        assert server.last_activity_utc.endswith("+00:00")
        assert server.is_session_alive(max_age=30.0) is True

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_session_stale_after_max_age_without_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-STALE",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        assert server.is_session_alive(max_age=30.0) is True

        fake_clock[0] += 31.0  # device went silent past the freshness window
        assert server.is_session_alive(max_age=30.0) is False

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_poll_refreshes_session_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every command poll proves the device is alive and resets the clock."""
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-KEEPALIVE",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    fake_clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: fake_clock[0])

    async def run() -> None:
        await server._handle_handshake(_MockRequest(_make_handshake_body()))

        fake_clock[0] += 20.0  # well under max_age, then the device polls
        await server._handle_command_poll(_MockRequest())

        fake_clock[0] += 20.0  # 40s since handshake, but only 20s since the poll
        assert server.is_session_alive(max_age=30.0) is True

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_concurrent_handshakes_leave_server_consistent() -> None:
    """50 parallel handshakes → session set, seq == 0, no partial state."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-RACE",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        reqs = [_MockRequest(_make_handshake_body()) for _ in range(50)]
        responses = await asyncio.gather(*(server._handle_handshake(r) for r in reqs))
        for resp in responses:
            assert resp.status == 202, f"handshake failed: {resp.status}"
        assert server.session is not None, "session never set under concurrency"
        assert server.seq == 0, f"seq corrupted by concurrent handshakes: {server.seq}"

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_concurrent_polls_produce_strictly_monotonic_seq() -> None:
    """N parallel polls must all get distinct seq values — no duplicates, no skips."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-POLL",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        # Prime with a handshake so session is set.
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        assert server.session is not None
        assert server.seq == 0

        n = 40
        reqs = [_MockRequest({}) for _ in range(n)]
        responses = await asyncio.gather(*(server._handle_command_poll(r) for r in reqs))
        seqs = [json.loads(r.body.decode("utf-8"))["seq"] for r in responses]
        assert sorted(seqs) == list(range(1, n + 1)), (
            f"seq not strictly monotonic under concurrency: sorted={sorted(seqs)}"
        )
        assert server.seq == n, f"final seq should equal number of polls: {server.seq} vs {n}"

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_during_polls_does_not_skip_seqs() -> None:
    """Handshake mid-flight resets seq to 0; subsequent polls resume monotonically."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-MIXED",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        # Prime + run polls, then re-handshake mid-flight.
        await server._handle_handshake(_MockRequest(_make_handshake_body()))
        polls_a = [server._handle_command_poll(_MockRequest({})) for _ in range(20)]
        handshake_b = server._handle_handshake(_MockRequest(_make_handshake_body()))
        polls_c = [server._handle_command_poll(_MockRequest({})) for _ in range(20)]

        results = await asyncio.gather(*polls_a, handshake_b, *polls_c)
        # Every individual call must have succeeded — no 500s, no exceptions.
        for r in results:
            assert r.status in (200, 202), f"unexpected status {r.status}"
        assert server.session is not None

    asyncio.run(run())


# ─────────────────────────────────────────────────────────────────────────
# Peer allowlist + anti-replay — LAN hardening (phase 6a/6b).
# Exercises the ingress filter and the handshake skew/rollback guards so
# a hostile LAN peer can't reset the session or leak metadata.
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_peer_allowlist_blocks_unknown_peer() -> None:
    """Requests from peers outside the allowlist get a 403 on every endpoint."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-ALLOW",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
        allowed_peers=frozenset({"192.168.1.10"}),
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        bad = _MockRequest(_make_handshake_body(), remote="10.0.0.99")
        resp = await server._handle_handshake(bad)
        assert resp.status == 403, "handshake from unknown peer must be 403"

        poll_resp = await server._handle_command_poll(_MockRequest({}, remote="10.0.0.99"))
        assert poll_resp.status == 403

        push_resp = await server._handle_property_push(_MockRequest({}, remote="10.0.0.99"))
        assert push_resp.status == 403

        status_resp = await server._handle_status(_MockRequest({}, remote="10.0.0.99"))
        assert status_resp.status == 403

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_peer_allowlist_admits_loopback_by_default() -> None:
    """Loopback peers are always trusted so run_lan_diagnostic still works."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-LOOP",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
        allowed_peers=frozenset({"192.168.1.10"}),
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        resp = await server._handle_handshake(_MockRequest(_make_handshake_body(), remote="127.0.0.1"))
        assert resp.status == 202, "loopback must be admitted implicitly"
        resp6 = await server._handle_status(_MockRequest({}, remote="::1"))
        assert resp6.status == 200

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_rejects_clock_skew_replay() -> None:
    """time_1 wildly far from wall-clock is treated as replay → 400."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-SKEW",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        # Years in the past — the old test fixture value.
        stale = _make_handshake_body(time_1=1_000_000_000)
        resp = await server._handle_handshake(_MockRequest(stale))
        assert resp.status == 400

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_rejects_rollback_after_accept() -> None:
    """Once time_1 is accepted, any earlier time_1 must be rejected."""
    import time as _time

    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-ROLLBACK",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        now = int(_time.time())
        # First accepts.
        first = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=now)))
        assert first.status == 202

        # Earlier time_1 (still inside the skew window but below last accepted) → rejected.
        replay = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=now - 60)))
        assert replay.status == 400

        # Later time_1 is accepted (cremalink uses int(time.time()) on device).
        progress = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=now + 2)))
        assert progress.status == 202

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_passes_random_1_verbatim() -> None:
    """random_1 must be used EXACTLY as the device sent it (issue #50 audit).

    The reference servers (cremalink, ECAMpy) never strip base64 padding on
    the inbound value: the device derives its session material from the
    string it sent, so canonicalizing on our side desyncs the KDF whenever
    the firmware keeps the padding. Verbatim pass-through is the compatible
    behaviour for both padded and unpadded senders.
    """
    import time as _time

    from custom_components.delonghi_coffee.lan import (
        DeLonghiLanServer,
        LanServerConfig,
        derive_session,
    )

    config = LanServerConfig(
        dsn="DSN-PAD",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        now = int(_time.time())
        # Peer sends random_1 with trailing `=` (valid base64 padding).
        body = {"key_exchange": {"random_1": "AAAABBBB==", "time_1": now}}
        resp = await server._handle_handshake(_MockRequest(body))
        assert resp.status == 202

        # Server's stored session must have been derived from the VERBATIM
        # value ("AAAABBBB=="), not a stripped form.
        payload = json.loads(resp.body.decode("utf-8"))
        random_2_from_resp = payload["random_2"]
        time_2 = payload["time_2"]
        verbatim = derive_session(
            "0123456789abcdef0123456789abcdef",
            "AAAABBBB==",
            random_2_from_resp,
            now,
            time_2,
        )
        assert server._session is not None
        assert server._session.app_crypto_key == verbatim.app_crypto_key

    asyncio.run(run())


# ─────────────────────────────────────────────────────────────────────────
# Issue #10 — PrimaDonna Soul firmware sends a non-UNIX time_1.
#
# Real handshake captured 2026-04-29 from @dalodzik (DSN AC000W040821014):
#
#   handshake: inbound from peer=192.168.178.129
#   handshake: reject peer=192.168.178.129 time_1=138962869177743
#                vs local now=1777437028 (max skew 1800s)
#
# Decoding 138962869177743:
#   - UNIX seconds → year ~6371 AD (impossible)
#   - UNIX µs      → year 6373 AD  (impossible)
#   - uptime ns    → 38.6 hours    (plausible: machine paired ~2 days)
#
# The correct interpretation is "uptime-ish monotonic counter, not a
# wall-clock". Anti-replay (the _last_handshake_time1 ratchet) still
# applies regardless of the unit, so we keep that protection but skip
# the wall-clock skew check when time_1 is far above any sensible UNIX
# epoch.
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_accepts_primadonna_soul_uptime_time1() -> None:
    """PrimaDonna Soul firmware (millcore) sends time_1 as uptime-ns ≈ 1.4e14.

    Locks the exact value from @dalodzik's beta.9 log so any future
    refactor of the skew check that re-rejects this handshake fails
    fast in CI.
    """
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="AC000W040821014",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        # Exact value lifted from dalodzik's home-assistant.log on 2026-04-29.
        body = _make_handshake_body(time_1=138_962_869_177_743)
        resp = await server._handle_handshake(_MockRequest(body))
        assert resp.status == 202, (
            f"PD Soul handshake rejected (status={resp.status}); the firmware "
            f"sends uptime-style time_1, not wall-clock seconds — see issue #10"
        )
        # Session must be live so subsequent commands can be encrypted.
        assert server.session is not None
        # And the value must be remembered for the anti-replay ratchet.
        # Per-peer dict structure (H-coffee-4): keyed by the peer IP that
        # _MockRequest defaults to ("192.168.1.42").
        assert server._last_handshake_time1["192.168.1.42"] == 138_962_869_177_743

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_accepts_nonmonotonic_uptime_time1() -> None:
    """A fresh non-wallclock handshake may have a lower numeric time_1."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-PDS-REPLAY",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        first = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=200_000_000_000_000)))
        assert first.status == 202

        # Distinct random_1 means this is a new handshake; the counter may
        # have reset or rolled over, so numerical rollback alone is not replay.
        reset = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=123_451_795_413)))
        assert reset.status == 202

        # A later value remains accepted as well.
        progress = await server._handle_handshake(_MockRequest(_make_handshake_body(time_1=200_000_000_000_001)))
        assert progress.status == 202

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_still_rejects_wallclock_skew_replay() -> None:
    """time_1 in the UNIX-seconds range but years out of phase must still
    reject (cremalink path). The fix for PD Soul must NOT relax this."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-WALLCLOCK",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        # 2001 epoch — same as test_handshake_rejects_clock_skew_replay,
        # duplicated here for clarity of intent post-fix.
        stale = _make_handshake_body(time_1=1_000_000_000)
        resp = await server._handle_handshake(_MockRequest(stale))
        assert resp.status == 400

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_replay_floor_is_per_peer_not_global() -> None:
    """H-coffee-4: wall-clock rollback state remains keyed by peer.

    Earlier behaviour stored a single global integer. A rogue peer
    inside the allowlist could establish a later but still in-skew wall
    clock value and reject another peer's legitimate earlier timestamp.

    The floor is tracked per peer so the rogue timestamp cannot block the
    real device.
    """
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-PER-PEER",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
        # Two peers in the allowlist so both can reach the handshake.
        allowed_peers=frozenset({"192.168.1.42", "192.168.1.99"}),
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        import time as _time

        now = int(_time.time())
        # The rogue peer's timestamp is 100 seconds ahead, still within the
        # configured 30-minute skew window, so it establishes a floor.
        rogue_body = _make_handshake_body(time_1=now + 100)
        resp_rogue = await server._handle_handshake(_MockRequest(rogue_body, remote="192.168.1.99"))
        assert resp_rogue.status == 202

        # The legitimate device sends its own (smaller) wall-clock
        # time_1 and is accepted — its floor is independent of the rogue
        # peer's. Both values remain within the configured clock-skew window.
        device_body = _make_handshake_body(time_1=now)
        resp_device = await server._handle_handshake(_MockRequest(device_body, remote="192.168.1.42"))
        assert resp_device.status == 202, f"Per-peer ratchet broken: device rejected at status={resp_device.status}"

        # Both per-peer timestamps are recorded.
        assert "192.168.1.99" in server._last_handshake_time1
        assert "192.168.1.42" in server._last_handshake_time1
        # And they are independent values.
        assert server._last_handshake_time1["192.168.1.99"] == now + 100
        assert server._last_handshake_time1["192.168.1.42"] == now

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_replay_within_same_peer_still_rejected() -> None:
    """The exact accepted key-exchange pair is rejected if replayed."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    config = LanServerConfig(
        dsn="DSN-SAME-PEER",
        lan_key="0123456789abcdef0123456789abcdef",
        advertised_ip="127.0.0.1",
        bind_host="127.0.0.1",
        allowed_peers=frozenset({"192.168.1.42"}),
    )
    server = DeLonghiLanServer(config)

    async def run() -> None:
        captured = _make_handshake_body(time_1=200_000_000_000_000)
        first = await server._handle_handshake(_MockRequest(captured, remote="192.168.1.42"))
        assert first.status == 202

        # Both nonce and time are byte-for-byte the same as the accepted pair.
        replay = await server._handle_handshake(_MockRequest(captured, remote="192.168.1.42"))
        assert replay.status == 400

    asyncio.run(run())


@pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")
def test_handshake_accepts_time1_digit_boundary_sequence_issue_97() -> None:
    """The reported uptime+Unix concatenation rollover is not a replay."""
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(
        LanServerConfig(
            dsn="DSN-ISSUE-97",
            lan_key="0123456789abcdef0123456789abcdef",
            advertised_ip="127.0.0.1",
            bind_host="127.0.0.1",
            allowed_peers=frozenset({"192.168.1.42"}),
        )
    )

    async def run() -> None:
        for time_1 in (
            997_548_051_795_412,
            100_374_862_179_541,
            111_955_261_179_542,
        ):
            response = await server._handle_handshake(
                _MockRequest(_make_handshake_body(time_1=time_1), remote="192.168.1.42")
            )
            assert response.status == 202, f"time_1={time_1} rejected: {response.status}"

        # The following value models a reboot: the uptime prefix is small,
        # while the wall-clock prefix has advanced.
        rebooted = await server._handle_handshake(
            _MockRequest(_make_handshake_body(time_1=123_451_795_413), remote="192.168.1.42")
        )
        assert rebooted.status == 202

    asyncio.run(run())


def test_invalidated_retry_is_not_delivered_on_next_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued alternate cannot brew after its safety witness changes."""
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.coordinator import BrewReceipt
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(LanServerConfig(dsn="DSN", lan_key=_LAN_KEY, advertised_ip="127.0.0.1"))
    server._session = _make_session()
    received = []
    monkeypatch.setattr(
        lan_module, "encrypt_app_to_device", lambda _session, payload: (received.append(payload) or "x", "y")
    )

    async def run():
        receipt = BrewReceipt(False, lambda _receipt: None, lambda: False)
        await server.enqueue_command({"properties": [{"property": {"value": "brew"}}]}, fetched=receipt)
        await server._handle_command_poll(_MockRequest())
        assert received == [build_heartbeat_payload(1)]
        assert not receipt.is_set()
        assert not server.has_pending

    asyncio.run(run())


def test_poll_age_tracks_data_plane_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    """poll_age ages from the last command poll or datapoint push (#148)."""
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(LanServerConfig(dsn="DSN", lan_key=_LAN_KEY, advertised_ip="127.0.0.1"))
    clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: clock[0])
    assert server.poll_age() is None
    server._record_poll_activity()
    assert server.poll_age() == 0.0
    clock[0] += 7.5
    assert server.poll_age() == 7.5


def test_session_activity_epoch_changes_after_stale_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.delonghi_coffee import lan as lan_module
    from custom_components.delonghi_coffee.const import LAN_SESSION_STALE_SECONDS
    from custom_components.delonghi_coffee.lan import DeLonghiLanServer, LanServerConfig

    server = DeLonghiLanServer(LanServerConfig(dsn="DSN", lan_key=_LAN_KEY, advertised_ip="127.0.0.1"))
    clock = [1000.0]
    monkeypatch.setattr(lan_module.time, "monotonic", lambda: clock[0])
    server._record_activity()
    epoch = server.activity_epoch
    clock[0] += LAN_SESSION_STALE_SECONDS + 1
    server._record_activity()
    assert server.activity_epoch == epoch + 1
