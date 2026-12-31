"""De'Longhi Coffee API — Gigya + Ayla Networks cloud integration."""

from __future__ import annotations

import base64
import binascii
import contextlib
import functools
import json
import re
import struct
import threading
import time
from datetime import UTC, date, datetime
from typing import Any

import requests

from .const import (
    APP_SIGNATURE,
    BEAN_NAME_MAX_BYTES,
    BEVERAGES,
    GIGYA_API_KEY,
    GIGYA_URL,
    MODEL_NAMES,
    OEM_TO_APP_MODEL,
    OPCODE_READ_BEAN_SYSTEM,
    OPCODE_SELECT_BEAN_SYSTEM,
    OPCODE_WRITE_BEAN_SYSTEM,
    REAUTH_DEDUP_WINDOW,
    REGIONS,
    REQUEST_TIMEOUT,
    RETRY_COUNT,
    RETRY_DELAY,
    TEMPLATE_BEVERAGE_KEYS,
    TRANSCODE_TABLE_URL,
    is_coffee_oem_model,
)
from .logger import ApiTimer, RateLimitTracker, get_logger, sanitize

_LOGGER = get_logger(__name__)


def _decode_utf16(data: bytes) -> str:
    """Decode UTF-16 text, auto-detecting endianness from null byte positions.

    De'Longhi stores names in UTF-16 but the endianness varies between
    properties (profile names vs custom recipe names). This detects
    whether null bytes sit at even positions (BE) or odd positions (LE).

    The decoder also stops at the first UTF-16 NUL terminator (two zero
    bytes aligned on a 2-byte boundary), so calling code can safely pass
    a fixed-size buffer that may contain trailing garbage from an
    adjacent struct field. Without this, fixed-width name slots leak into
    each other and produce concatenated strings like ``Bean1Bean2…``
    (observed 2026-05-01 on Bastien's machine: ``"PrédéfiniDémarrer\\x01Ā"``,
    ``"Grains 1ఁ̀ā"``, ``"Grains café 6Φλιτζά"``).
    """
    if len(data) < 2:
        return ""
    # Sample the first 20 bytes at most. Trim to an even length so the
    # even/odd split is symmetric and safe even when ``data`` has an odd
    # size (would otherwise let the BE counter peek past the LE counter).
    sample_len = min(len(data), 20)
    sample_len -= sample_len % 2
    nulls_even = sum(1 for i in range(0, sample_len, 2) if data[i] == 0)
    nulls_odd = sum(1 for i in range(1, sample_len, 2) if data[i] == 0)
    encoding = "utf-16-be" if nulls_even >= nulls_odd else "utf-16-le"

    # Truncate at the first 2-byte-aligned UTF-16 NUL terminator.
    # We work pairwise: a pair of zero bytes ends the string regardless of
    # endianness, since UTF-16 surrogates and characters never have both
    # halves at zero (other than U+0000 itself).
    cutoff = len(data) - (len(data) % 2)
    for i in range(0, cutoff - 1, 2):
        if data[i] == 0 and data[i + 1] == 0:
            cutoff = i
            break
    truncated = data[:cutoff]

    decoded = truncated.decode(encoding, errors="replace")
    # Strip control chars in the C0 range (0x00-0x1F except \t and \n) which
    # leak from sentinel/length-prefix bytes some firmwares place between
    # struct fields. Keep printable + whitespace.
    cleaned = "".join(ch for ch in decoded if ch == "\t" or ch == "\n" or ord(ch) >= 0x20)
    return cleaned.strip()


# _ensure_token refreshes when within 300s of expiry, so any TTL <= 300 would
# trigger a refresh on every single request. Clamp the server-provided
# expires_in to a sane floor to avoid a refresh storm on absurd/negative values.
_MIN_TOKEN_TTL_SECONDS = 600


def _clamp_token_ttl(expires_in: Any, default: int = 86400) -> float:
    """Coerce an Ayla ``expires_in`` to a usable TTL in seconds.

    Non-numeric → ``default``; numeric but below the refresh window floor →
    clamped to :data:`_MIN_TOKEN_TTL_SECONDS` (F-API-08).
    """
    try:
        ttl = float(expires_in)
    except (TypeError, ValueError):
        ttl = float(default)
    return max(ttl, float(_MIN_TOKEN_TTL_SECONDS))


def _parse_ayla_timestamp(raw: Any) -> datetime | None:
    """Normalise an Ayla ``data_updated_at`` to an aware UTC datetime.

    Ayla writes ``2026-12-06T22:02:46Z`` for the properties endpoint; a naive
    or offset-bearing stamp is accepted and converted. Anything unparsable
    returns ``None`` — the caller drops the age rather than guessing it.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class DeLonghiAuthError(Exception):
    """Authentication error."""


class DeLonghiRegionNotSupportedError(DeLonghiAuthError):
    """The selected region is not supported by this integration (issue #138).

    Raised when the Ayla tenant for the chosen region answers 404
    ``Could not find application`` to ``token_sign_in``: the application pair
    the integration ships is not registered in that tenant (China). This is
    not a credential problem, so the config flow must not show
    ``invalid_auth``. Subclass of :class:`DeLonghiAuthError` so every generic
    auth handler keeps working; ``config_flow`` catches it first and maps it
    to its own error key.
    """


class DeLonghiApiError(Exception):
    """API communication error."""


class DeLonghiUnsupportedError(DeLonghiApiError):
    """The targeted command/property does not exist on this device.

    Raised when every candidate command endpoint returns 404 — the model
    simply doesn't expose it. Subclass of :class:`DeLonghiApiError` so existing
    ``except DeLonghiApiError`` handlers still catch it, but distinguished so
    the retry decorator treats it as definitive (no point retrying a property
    that will never exist).
    """


def _retry(func):  # noqa: ANN001, ANN202
    """Retry decorator with exponential backoff (3 attempts, 2/4/8s delays).

    - 404: no retry (property doesn't exist)
    - 401: re-authenticate then retry
    - 429: longer backoff (rate limited by Ayla)
    - Other errors: exponential backoff
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        last_err: Exception | None = None
        for attempt in range(1, RETRY_COUNT + 1):
            try:
                return func(*args, **kwargs)
            except DeLonghiAuthError:
                raise
            except (requests.RequestException, DeLonghiApiError) as err:
                # Don't retry 404s — property doesn't exist, retrying won't help.
                # Same for DeLonghiUnsupportedError (all endpoints 404'd): the
                # model doesn't expose this command, so retrying — including a
                # second, outer @_retry wrapper — only wastes time and quota.
                if isinstance(err, DeLonghiUnsupportedError):
                    raise
                if isinstance(err, requests.HTTPError) and err.response is not None and err.response.status_code == 404:
                    raise
                # Re-authenticate on 401 (token revoked server-side).
                # Guard against recursion: if we are already re-authenticating
                # and still hit 401, propagate instead of re-entering the
                # auth path (which would just fail the same way).
                if isinstance(err, requests.HTTPError) and err.response is not None and err.response.status_code == 401:
                    self_obj = args[0]
                    # F-API-04: serialize on the same lock _ensure_token()
                    # uses for proactive refresh. Without it, several
                    # executor threads hitting 401 on the same stale token
                    # could all observe ``_reauthenticating is False``, all
                    # flip it to True, and all call authenticate()
                    # concurrently — racing on session/token state.
                    with self_obj._token_lock:
                        if getattr(self_obj, "_reauthenticating", False):
                            _LOGGER.error("Got 401 during re-authentication, aborting retry loop")
                            raise DeLonghiAuthError("re-authentication itself returned 401") from err
                        # Another thread may have refreshed the token while
                        # we were waiting for the lock. Re-authenticating
                        # again immediately would waste already rate-limited
                        # Ayla/Gigya quota (issue #18) for no benefit — skip
                        # it and just retry with the now-fresh token.
                        recently_reauthed = (
                            self_obj._last_401_reauth_monotonic is not None
                            and time.monotonic() - self_obj._last_401_reauth_monotonic < REAUTH_DEDUP_WINDOW
                        )
                        if recently_reauthed:
                            _LOGGER.debug(
                                "Got 401 but another call just re-authenticated < %.0fs ago, skipping redundant auth",
                                REAUTH_DEDUP_WINDOW,
                            )
                        else:
                            _LOGGER.warning("Got 401, re-authenticating")
                            self_obj._reauthenticating = True
                            try:
                                # H-coffee-3 (2026-05-08): do NOT suppress auth/api
                                # errors raised by authenticate() itself. The earlier
                                # ``contextlib.suppress(DeLonghiAuthError,
                                # DeLonghiApiError)`` swallowed the real reason (bad
                                # password, Gigya 502, etc.), let the loop retry the
                                # SAME call two more times — wasting Gigya quota —
                                # and surfaced the generic ``function failed after
                                # N attempts`` message. The coordinator then mapped
                                # that to UpdateFailed (transient) and HA never
                                # prompted the user for reauth. Propagating the
                                # original error lets the coordinator translate it
                                # into ConfigEntryAuthFailed (auth) or UpdateFailed
                                # (api) with the actual reason.
                                try:
                                    self_obj.authenticate()
                                    self_obj._last_401_reauth_monotonic = time.monotonic()
                                except (DeLonghiAuthError, DeLonghiApiError):
                                    self_obj._reauthenticating = False
                                    raise
                            finally:
                                self_obj._reauthenticating = False
                # Rate limited — longer backoff
                if isinstance(err, requests.HTTPError) and err.response is not None and err.response.status_code == 429:
                    delay = RETRY_DELAY * (2**attempt)  # 4, 8, 16s for 429
                    _LOGGER.warning(
                        "Rate limited (429) on %s — backing off %ds (attempt %d/%d)",
                        func.__name__,
                        delay,
                        attempt,
                        RETRY_COUNT,
                    )
                    time.sleep(delay)
                    last_err = err
                    continue
                last_err = err
                if attempt < RETRY_COUNT:
                    delay = RETRY_DELAY * (2 ** (attempt - 1))  # 2, 4s exponential
                    _LOGGER.debug(
                        "Attempt %d/%d failed for %s: %s — retrying in %ds",
                        attempt,
                        RETRY_COUNT,
                        func.__name__,
                        err,
                        delay,
                    )
                    time.sleep(delay)
        # The error text embeds the last exception, which for HTTPError is
        # requests' message containing the FULL URL — DSN included (audit
        # 2026-11-05). This string reaches HA's error log (via UpdateFailed)
        # and the diagnostics dump (via coordinator.last_exception), so it is
        # sanitized at the source, not only at each sink.
        raise DeLonghiApiError(
            f"{func.__name__} failed after {RETRY_COUNT} attempts: {sanitize(last_err)}"
        ) from last_err

    return wrapper


class DeLonghiApi:
    """API client for De'Longhi coffee machines via Ayla Networks."""

    def __init__(self, email: str, password: str, region: str = "EU", oem_model: str = "") -> None:
        self._email = email
        self._password = password
        self._session = requests.Session()
        self._ayla_token: str | None = None
        self._ayla_refresh: str | None = None
        self._token_expires: float = 0
        # Serialize concurrent token refresh from executor threads (coordinator
        # poll + button press + select change can all race past the expiry
        # check and trigger duplicate refresh_token POSTs).
        self._token_lock = threading.Lock()
        self._devices: list[dict[str, Any]] = []
        self._device_name: str | None = None
        self._sw_version: str | None = None
        self._oem_model: str = oem_model
        self._custom_recipe_names: dict[int, str] = {}
        # Issue #135: which Ayla property fed each counter key, filled in by
        # ``parse_counters`` and read back by ``parse_counter_freshness``. A list
        # because a computed counter (the PrimaDonna total) has several.
        self._counter_sources: dict[str, list[str]] = {}

        # Gigya always uses EU1 (confirmed from app manifest)
        self._gigya_url: str = GIGYA_URL

        # Region-specific Ayla endpoints AND credentials
        self._region: str = region
        region_cfg = REGIONS.get(region, REGIONS["EU"])
        self._ayla_app_id: str = region_cfg["ayla_app_id"]
        self._ayla_app_secret: str = region_cfg["ayla_app_secret"]
        self._ayla_user: str = region_cfg["ayla_user"]
        self._ayla_ads: str = region_cfg["ayla_ads"]

        # Cache which command property works for this model
        # For PrimaDonna (DL-pd-*): data_request without app_id
        # For Eletta/Striker (DL-striker-*): app_data_request with app_id
        # DL-millcore = PrimaDonna Soul firmware on later production runs
        # (issue #34): same routing as DL-pd-*, and the packet WITHOUT app_id
        # must be tried first — the cloud accepts the app_id variant (HTTP
        # 201) but the machine silently ignores it.
        self._cmd_property: str | None = None
        if oem_model.startswith(("DL-pd-", "DL-millcore")):
            self._cmd_property = "data_request"
        elif oem_model.startswith("DL-striker-"):
            self._cmd_property = "app_data_request"

        # Cache whether ping_connected is supported (None = unknown, False = not supported)
        self._ping_supported: bool | None = None
        # When all app-session property names 404ed, we stop hammering but
        # retry later — property templates can be absent at boot, and a
        # permanent lock-out hid the working `device_connected` path on
        # PrimaDonna Soul for the whole lifetime of the config entry (#50).
        self._ping_retry_after: float = 0.0

        # Guard flag used by the _retry decorator to prevent recursive
        # re-authentication when the auth endpoint itself returns 401.
        self._reauthenticating: bool = False
        # Monotonic timestamp of the last 401-triggered re-authentication
        # that succeeded. Lets a thread that acquires _token_lock shortly
        # after another thread just refreshed skip a redundant authenticate()
        # call (F-API-04) — see REAUTH_DEDUP_WINDOW.
        self._last_401_reauth_monotonic: float | None = None

        # Rate limiting tracker
        self._rate_tracker = RateLimitTracker()

        # TranscodeTable cache (fetched from De'Longhi backend)
        # Credit: TranscodeTable approach from FrozenGalaxy/PyDeLonghiAPI
        self._transcode_table: list[dict] | None = None
        self._model_info: dict[str, Any] | None = None

    def close(self) -> None:
        """Close the underlying requests.Session.

        Called from async_unload_entry — without it every reload leaks the
        Session's keep-alive socket pool to the GC (audit M3).
        """
        with contextlib.suppress(Exception):  # noqa: BLE001 — teardown must never raise
            self._session.close()

    @property
    def rate_tracker(self) -> RateLimitTracker:
        """Return the API rate limit tracker."""
        return self._rate_tracker

    @property
    def model_info(self) -> dict[str, Any] | None:
        """Return cached model info from TranscodeTable matching."""
        return self._model_info

    @property
    def cloud_monitor_reliable(self) -> bool:
        """True when the machine keeps its cloud monitor pushed alive.

        Issue #47: the power-on confirmation ladder only dares to leave the
        switch OFF when a silent machine really means "ignored". On the
        striker family (Eletta Explore, ``app_data_request``) the cloud
        monitor is pushed by the machine itself — a healthy monitor is proven
        by the reporter's own logs. On DL-pd-*/DL-millcore (PrimaDonna Soul,
        ``data_request``) the cloud monitor is frozen until the Coffee Link
        app opens a session (issue #50), so "no fresh monitor" proves
        nothing there and the legacy assumed-on behaviour must stay.
        """
        return self._cmd_property == "app_data_request"

    @property
    def device_name(self) -> str | None:
        """Return device product name from last get_devices call."""
        return self._device_name

    @property
    def sw_version(self) -> str | None:
        """Return device software version from last get_devices call."""
        return self._sw_version

    # ── Model identification (TranscodeTable) ─────────────────────────
    # Credit: TranscodeTable approach from FrozenGalaxy/PyDeLonghiAPI

    # Binary serial payload: 6 SKU digits + 2 exec alphanum + 2 year + 2 month
    # + 2 day + 1 letter + 4 production seq = 19 printable ASCII chars.
    # Framed by 6 bytes of device-specific header and 3 bytes of trailer (CRC).
    _BINARY_SERIAL_RE = re.compile(rb"(\d{6}[A-Z0-9]{2}\d{6}[A-Z0-9]\d{4})")
    _BINARY_SERIAL_HEADER_LEN = 6
    _BINARY_SERIAL_PAYLOAD_LEN = 19
    _BINARY_SERIAL_TRAILER_LEN = 3
    _BINARY_SERIAL_FRAME_LEN = _BINARY_SERIAL_HEADER_LEN + _BINARY_SERIAL_PAYLOAD_LEN + _BINARY_SERIAL_TRAILER_LEN

    @staticmethod
    def parse_serial_number(value: str | None) -> dict[str, Any] | None:
        """Parse ``d270_serialnumber`` to extract SKU digits and production info.

        Two known formats are supported:

        1. **Legacy plaintext** — e.g. ``ECAM61075MB12345``. Digit sequences
           are concatenated for TranscodeTable matching.
        2. **Binary envelope (base64)** — e.g. ``0BuhDwDNMjE3MDU1...D9pg==``.
           Decodes to a 6-byte header, a 19-char ASCII payload laid out as
           ``CCCCCC EE AA MM GG L PPPP`` (codice / esecuzione / anno / mese /
           giorno / lettera / produzione per De'Longhi service documentation),
           and a 3-byte trailer (CRC). Exposes year/month/day/execution/
           production fields alongside SKU digits.

        Returns ``None`` for empty input. Falls back to plaintext regex when
        base64 decoding fails or the payload structure does not match.
        """
        if not value:
            return None

        binary = DeLonghiApi._try_decode_binary_serial(value)
        if binary is not None:
            return binary

        # Plaintext fallback — concatenate all digit runs for SKU matching.
        digits = re.findall(r"\d+", value)
        return {
            "raw": value,
            "digits": "".join(digits),
            "format": "plaintext",
        }

    @staticmethod
    def _try_decode_binary_serial(value: str) -> dict[str, Any] | None:
        """Attempt to decode a base64-framed binary serial envelope.

        Returns the structured dict on success, ``None`` if the input is not
        a well-formed binary envelope (caller falls back to plaintext).
        """
        # Base64 payload must be exclusively b64 alphabet (+ padding) and at
        # least ~28 bytes encoded. Short plaintext ("ECAM...") or noisy
        # strings ("!!!not_base64!!!") are rejected here before attempting
        # decode to avoid false positives.
        if len(value) < 28 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value):
            return None
        try:
            decoded = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            return None

        # Require the documented frame size (header + payload + trailer) and
        # only search within the payload slice. This rejects envelopes where
        # random bytes happen to match the SKU pattern at the wrong offset
        # (CodeRabbit review on PR #19).
        if len(decoded) < DeLonghiApi._BINARY_SERIAL_FRAME_LEN:
            return None
        payload_slice = decoded[DeLonghiApi._BINARY_SERIAL_HEADER_LEN : -DeLonghiApi._BINARY_SERIAL_TRAILER_LEN]
        match = DeLonghiApi._BINARY_SERIAL_RE.search(payload_slice)
        if match is None:
            return None

        payload = match.group(1).decode("ascii")
        # Layout: CCCCCC EE AA MM GG L PPPP (6 + 2 + 2 + 2 + 2 + 1 + 4)
        sku = payload[0:6]
        execution = payload[6:8]
        year_suffix = payload[8:10]
        month = payload[10:12]
        day = payload[12:14]
        letter = payload[14:15]
        production = payload[15:19]

        try:
            year = 2000 + int(year_suffix)
            # Build a real date object to reject calendrically impossible
            # combinations like 2025-02-31 that pass naive range checks
            # (CodeRabbit review on PR #19).
            production_date = date(year, int(month), int(day))
        except ValueError:
            return None

        month_int = production_date.month
        day_int = production_date.day

        return {
            "raw": value,
            # Concatenated digits feed downstream TranscodeTable matching; the
            # execution field is skipped because it may contain letters (e.g.
            # "ZZ") and the first 6 digits — the SKU/codice — are what the
            # matcher consumes.
            "digits": sku + year_suffix + month + day + production,
            "sku": sku,
            "execution": execution,
            "year": year,
            "month": month_int,
            "day": day_int,
            "letter": letter,
            "production": production,
            "format": "binary",
        }

    @staticmethod
    def match_transcode_table(
        table: list[dict],
        sku_digits: str | None = None,
        oem_model: str | None = None,
    ) -> dict[str, Any] | None:
        """Match a machine in the TranscodeTable by SKU digits or OEM model.

        Priority: SKU digits match > OEM model mapping.
        Returns the first matching machine entry with all capability fields.
        """
        # Try SKU digits match first (most precise)
        if sku_digits and len(sku_digits) >= 6:
            suffix = sku_digits[:6]  # First 6 digits from serial
            for machine in table:
                pc = machine.get("product_code", "")
                if pc.endswith(suffix) and machine.get("appModelId") != "default":
                    return machine

        # Fall back to OEM model → appModelId mapping
        if oem_model:
            target_app_id = OEM_TO_APP_MODEL.get(oem_model)
            if target_app_id:
                for machine in table:
                    if machine.get("appModelId") == target_app_id:
                        return machine

        return None

    def fetch_transcode_table(self) -> None:
        """Fetch and cache the TranscodeTable from De'Longhi backend.

        Gracefully degrades if the fetch fails (returns None, uses fallbacks).
        """
        if self._transcode_table is not None:
            return  # Already cached

        try:
            resp = self._session.post(
                TRANSCODE_TABLE_URL,
                json={"locale": "en_US", "currentVersion": "1.0"},
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code == 200:
                data = resp.json()
                self._transcode_table = data.get("machines", [])
                _LOGGER.info("TranscodeTable loaded: %d machines", len(self._transcode_table))
            else:
                _LOGGER.warning("TranscodeTable fetch failed: HTTP %d", resp.status_code)
        except requests.RequestException as err:
            _LOGGER.warning("TranscodeTable fetch network error: %s", err)
        except ValueError as err:
            # JSON decode failure — backend returned non-JSON.
            _LOGGER.warning("TranscodeTable fetch: invalid JSON payload (%s)", err)

    def identify_model(self, props: dict[str, Any]) -> dict[str, Any]:
        """Identify the machine model from properties and TranscodeTable.

        Returns a dict with model info:
        - name: Friendly display name
        - appModelId: TranscodeTable application model ID
        - nProfiles, nStandardRecipes, connectionType, protocolVersion (if available)
        """
        # Return cached result
        if self._model_info is not None:
            return self._model_info

        # Parse serial number for SKU matching
        serial_prop = props.get("d270_serialnumber", {})
        serial_val = serial_prop.get("value") if isinstance(serial_prop, dict) else None
        serial_info = self.parse_serial_number(serial_val)
        sku_digits = serial_info["digits"] if serial_info else None

        # Try TranscodeTable match
        if self._transcode_table:
            match = self.match_transcode_table(
                self._transcode_table,
                sku_digits=sku_digits,
                oem_model=self._oem_model,
            )
            if match:
                self._model_info = match
                _LOGGER.info(
                    "Model identified: %s (%s) via TranscodeTable",
                    match.get("name"),
                    match.get("appModelId"),
                )
                return self._model_info

        # Fallback to static MODEL_NAMES
        friendly = MODEL_NAMES.get(self._oem_model, self._oem_model)
        self._model_info = {
            "name": friendly,
            "appModelId": OEM_TO_APP_MODEL.get(self._oem_model, self._oem_model),
            "source": "fallback",
        }
        _LOGGER.info("Model identified (fallback): %s", friendly)
        return self._model_info

    def authenticate(self) -> bool:
        """Full auth flow: Gigya login -> JWT -> Ayla token_sign_in."""
        # The email goes through sanitize() (audit 2026-11-05): HA logs are
        # routinely pasted into GitHub issues, and logger.py already carries
        # an email-masking pattern for exactly this — it just was never
        # applied to these three lines, so the user's address landed in the
        # log verbatim on every auth attempt (DEBUG) and on every failure
        # (ERROR, always visible without debug mode).
        _LOGGER.debug("Authenticating %s (Ayla ADS: %s)", sanitize(self._email), self._ayla_ads)
        try:
            # Step 1: Gigya login
            gigya_resp = self._session.post(
                f"{self._gigya_url}/accounts.login",
                data={
                    "loginID": self._email,
                    "password": self._password,
                    "apiKey": GIGYA_API_KEY,
                    "targetEnv": "mobile",
                    "include": "id_token,profile,data,preferences",
                    "sessionExpiration": "7776000",
                    "httpStatusCodes": "true",
                },
                timeout=REQUEST_TIMEOUT,
            )
            gigya_data = gigya_resp.json()

            if gigya_resp.status_code != 200 or gigya_data.get("errorCode", 0) != 0:
                _LOGGER.error(
                    "Gigya login failed for %s: %s",
                    sanitize(self._email),
                    gigya_data.get("errorMessage", "Unknown error"),
                )
                # Gigya's errorMessage is server-controlled and can echo the
                # loginID (the very address the three lines above went out of
                # their way to mask) — sanitize the text that escapes into
                # HA logs and last_exception via this exception (audit 2026-11-05).
                raise DeLonghiAuthError(f"Gigya login failed: {sanitize(gigya_data.get('errorMessage', 'Unknown'))}")

            id_token: str | None = gigya_data.get("id_token")
            if not id_token:
                # Try from sessionInfo
                id_token = gigya_data.get("sessionInfo", {}).get("sessionToken")

            if not id_token:
                _LOGGER.error("No id_token in Gigya response for %s", sanitize(self._email))
                raise DeLonghiAuthError("No id_token in Gigya response")

            # Step 2: Get long-lived JWT (requires sessionInfo)
            session_info = gigya_data.get("sessionInfo", {})
            session_token = session_info.get("sessionToken")
            session_secret = session_info.get("sessionSecret")

            jwt_token: str = id_token  # default to id_token from step 1
            if session_token and session_secret:
                jwt_resp = self._session.post(
                    f"{self._gigya_url}/accounts.getJWT",
                    data={
                        "oauth_token": session_token,
                        "secret": session_secret,
                        "apiKey": GIGYA_API_KEY,
                        "fields": "data.favoriteStoreId",
                        "expiration": "7776000",
                        "httpStatusCodes": "true",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                jwt_data = jwt_resp.json()
                jwt_token = jwt_data.get("id_token", id_token)
            else:
                _LOGGER.debug("No sessionInfo, using id_token directly")

            # Step 3: Ayla token_sign_in (must be JSON + provider to get push-capable token)
            ayla_resp = self._session.post(
                f"{self._ayla_user}/api/v1/token_sign_in",
                json={
                    "app_id": self._ayla_app_id,
                    "app_secret": self._ayla_app_secret,
                    "provider": "gigya_eu1_field",
                    "token": jwt_token,
                },
                timeout=REQUEST_TIMEOUT,
            )

            if ayla_resp.status_code != 200:
                _LOGGER.error("Ayla auth failed: %s %s", ayla_resp.status_code, sanitize(ayla_resp.text[:200]))
                # Issue #138: the China tenant rejects the application pair it
                # does not know with 404 "Could not find application". That is
                # a known region limitation, not a wrong password — let the
                # config flow say so instead of showing invalid_auth.
                if (
                    self._region == "CN"
                    and ayla_resp.status_code == 404
                    and "Could not find application" in ayla_resp.text
                ):
                    raise DeLonghiRegionNotSupportedError(
                        "Ayla China rejected the application pair: 404 Could not find application "
                        "(see docs/china-region-limitation.md, issue #138)"
                    )
                raise DeLonghiAuthError(f"Ayla auth failed: {ayla_resp.status_code}")

            ayla_data: dict[str, Any] = ayla_resp.json()
            self._ayla_token = ayla_data["access_token"]
            self._ayla_refresh = ayla_data.get("refresh_token")
            self._token_expires = time.time() + _clamp_token_ttl(ayla_data.get("expires_in"))

            _LOGGER.info("De'Longhi auth successful")
            return True

        except DeLonghiAuthError:
            raise
        except KeyError as err:
            _LOGGER.error("Missing expected key in auth response: %s", err)
            raise DeLonghiAuthError(f"Malformed auth response: {err}") from err
        except ValueError as err:
            _LOGGER.error("Invalid JSON in auth response: %s", err)
            raise DeLonghiApiError(f"Invalid response: {err}") from err
        except requests.RequestException as err:
            _LOGGER.error("Network error during auth: %s", err)
            raise DeLonghiApiError(f"Network error: {err}") from err

    def _ensure_token(self) -> None:
        """Refresh token if expired (thread-safe via double-checked lock)."""
        # Fast path: token still valid, no lock needed
        if time.time() < self._token_expires - 300:
            return
        with self._token_lock:
            # Re-check after acquiring lock (another thread may have refreshed)
            if time.time() < self._token_expires - 300:
                return
            if self._ayla_refresh:
                try:
                    resp = self._session.post(
                        f"{self._ayla_user}/users/refresh_token.json",
                        json={"user": {"refresh_token": self._ayla_refresh}},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if resp.status_code == 200:
                        data: dict[str, Any] = resp.json()
                        self._ayla_token = data["access_token"]
                        self._ayla_refresh = data.get("refresh_token", self._ayla_refresh)
                        self._token_expires = time.time() + _clamp_token_ttl(data.get("expires_in"))
                        return
                except (requests.RequestException, KeyError, ValueError) as err:
                    _LOGGER.debug("Token refresh failed, re-authenticating: %s", err)
            self.authenticate()

    def _headers(self) -> dict[str, str]:
        self._ensure_token()
        return {
            "Authorization": f"auth_token {self._ayla_token}",
            "Content-Type": "application/json",
            "x-ayla-source": "Mobile",
        }

    def coffee_devices(self) -> list[dict[str, Any]]:
        """Return only the coffee-machine devices from the last get_devices().

        Filters out non-coffee De'Longhi appliances that may share the Ayla
        account (e.g. Pinguino air conditioners, oem_model ``DL-pac``).
        Unmapped/empty models are kept (benefit of the doubt). See
        :func:`const.is_coffee_oem_model` and issue #30.
        """
        return [d for d in self._devices if is_coffee_oem_model(d.get("oem_model") or d.get("model"))]

    @_retry
    def get_devices(self) -> list[dict[str, Any]]:
        """Get all De'Longhi devices."""
        resp = self._session.get(
            f"{self._ayla_ads}/apiv1/devices.json",
            headers=self._headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        self._devices = [d["device"] for d in resp.json()]

        # Store device info from the first *coffee* device. A single Ayla
        # account can also carry other De'Longhi appliances (Pinguino A/C =
        # oem_model "DL-pac") which must never drive coffee-command routing
        # or device metadata (issue #30).
        coffee = self.coffee_devices()
        if coffee:
            dev = coffee[0]
            self._device_name = dev.get("product_name")
            self._sw_version = dev.get("sw_version")
            # Backfill oem_model from Ayla metadata if the config entry
            # didn't carry it (older installs predate model detection).
            # Without this, ContentStack + cmd_property routing both fail
            # silently on PrimaDonna Soul / etc.
            if not self._oem_model:
                ayla_oem = dev.get("oem_model") or dev.get("model")
                if ayla_oem:
                    self._oem_model = ayla_oem
                    _LOGGER.info(
                        "Backfilled oem_model from Ayla metadata: %s",
                        ayla_oem,
                    )
                    # Re-apply the cmd_property routing now that we know
                    # the model — mirrors the __init__ branch. DL-millcore
                    # routes like DL-pd-* (issue #34).
                    if ayla_oem.startswith(("DL-pd-", "DL-millcore")):
                        self._cmd_property = "data_request"
                    elif ayla_oem.startswith("DL-striker-"):
                        self._cmd_property = "app_data_request"

        return self._devices

    @_retry
    def get_properties(self, dsn: str, names: list[str] | None = None) -> dict[str, Any]:
        """Get properties for a device. If names is provided, limits response."""
        with ApiTimer("get_properties", self._rate_tracker):
            params = [("names[]", n) for n in names] if names else None
            resp = self._session.get(
                f"{self._ayla_ads}/apiv1/dsns/{dsn}/properties.json",
                headers=self._headers(),
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            result = {p["property"]["name"]: p["property"] for p in resp.json()}
            _LOGGER.debug(
                "get_properties(names=%s): %d properties (%s)",
                names,
                len(result),
                ", ".join(sorted(result.keys())[:20]) + ("..." if len(result) > 20 else ""),
            )
            return result

    @_retry
    def get_property(self, dsn: str, name: str) -> dict[str, Any]:
        """Get a single property."""
        resp = self._session.get(
            f"{self._ayla_ads}/apiv1/dsns/{dsn}/properties/{name}.json",
            headers=self._headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json().get("property", {})

    def get_lan_config(self, dsn: str) -> dict[str, Any]:
        """Get LAN connection config (lan_key, lan_enabled, IP).

        Returns dict with:
          - lan_enabled: bool
          - lanip_key: str (AES key for local LAN crypto)
          - lanip_key_id: int
          - lan_ip: str (machine's local IP)
          - status: str (Online/Offline)
        """
        result: dict[str, Any] = {
            "lan_enabled": False,
            "lanip_key": None,
            "lanip_key_id": None,
            "lan_ip": None,
            "status": None,
        }

        # Get device info for lan_enabled and IP
        try:
            resp = self._session.get(
                f"{self._ayla_ads}/apiv1/dsns/{dsn}.json",
                headers=self._headers(),
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            device = resp.json().get("device", {})
            result["lan_enabled"] = bool(device.get("lan_enabled", False))
            result["lan_ip"] = device.get("lan_ip")
            result["status"] = device.get("connection_status")
            _LOGGER.debug(
                "LAN config for %s: enabled=%s, ip=%s, status=%s",
                dsn,
                result["lan_enabled"],
                result["lan_ip"],
                result["status"],
            )
        except (requests.RequestException, DeLonghiApiError) as err:
            _LOGGER.debug("Failed to get device info for %s: %s", dsn, err)

        # Get LAN key from connection_config endpoint
        if result["lan_enabled"]:
            try:
                resp = self._session.get(
                    f"{self._ayla_ads}/apiv1/devices/{dsn}/lan.json",
                    headers=self._headers(),
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                lanip = resp.json().get("lanip", {})
                result["lanip_key"] = lanip.get("lanip_key")
                result["lanip_key_id"] = lanip.get("lanip_key_id")
                _LOGGER.debug(
                    "LAN key for %s: key_id=%s, key=%s",
                    dsn,
                    result["lanip_key_id"],
                    "***" if result["lanip_key"] else "None",
                )
            except (requests.RequestException, DeLonghiApiError) as err:
                _LOGGER.debug("Failed to get LAN key for %s: %s", dsn, err)
                # Try alternative endpoint
                try:
                    resp = self._session.get(
                        f"{self._ayla_ads}/apiv1/devices/{dsn}/connection_config.json",
                        headers=self._headers(),
                        timeout=REQUEST_TIMEOUT,
                    )
                    resp.raise_for_status()
                    cfg = resp.json()
                    result["lanip_key"] = cfg.get("local_key")
                    result["lanip_key_id"] = cfg.get("local_key_id")
                    _LOGGER.debug(
                        "LAN key (alt) for %s: key_id=%s",
                        dsn,
                        result["lanip_key_id"],
                    )
                except (requests.RequestException, DeLonghiApiError) as err2:
                    _LOGGER.debug("Failed alt LAN key for %s: %s", dsn, err2)

        _LOGGER.info(
            "LAN config result: enabled=%s, ip=%s, key=%s, status=%s",
            result["lan_enabled"],
            result["lan_ip"],
            "present" if result["lanip_key"] else "MISSING",
            result["status"],
        )
        return result

    def _build_packet(self, ecam_bytes: bytes, include_app_id: bool = True) -> str:
        """Build WiFi packet -> Base64.

        Newer models (Eletta Explore): ECAM + timestamp + app_id
        Older models (PrimaDonna Soul): ECAM + timestamp only
        """
        ts = struct.pack(">I", int(time.time()))
        if include_app_id:
            full = ecam_bytes + ts + APP_SIGNATURE
        else:
            full = ecam_bytes + ts
        return base64.b64encode(full).decode()

    @_retry
    def send_command(self, dsn: str, ecam_bytes: bytes) -> bool:
        """Send an ECAM command to the machine.

        Newer models (Eletta Explore): app_data_request, packet with app_id
        Older models (PrimaDonna Soul): data_request, packet without app_id

        For PrimaDonna Soul, we try BOTH packet formats (with/without app_id)
        because different firmware versions may require different formats even
        on the same property endpoint.

        The command property is determined by model (DL-pd-* vs DL-striker-*).
        If model is unknown, auto-detects by trying both — but only caches
        when one returns 404 (proving the other is correct). A 201 from Ayla
        only means "datapoint accepted by cloud", NOT "machine received it".
        """
        self._rate_tracker.record()
        headers = self._headers()

        # Build attempt list: (property_name, include_app_id).
        #
        # The Ayla cloud accepts BOTH packet shapes with HTTP 201 regardless
        # of which one the machine firmware actually acts on. Two DL-millcore
        # units observed in the wild behave OPPOSITELY (issues #10 vs #34):
        # Uchomar's machine only acts on the no-app_id packet, lodzen's only
        # on the with-app_id one (its command echoes carry the APP_SIGNATURE).
        # Since a single 201 cannot tell us which shape landed, the
        # data_request family sends BOTH shapes back-to-back — each firmware
        # acts on exactly one and ignores the other (its ECAM parser rejects
        # the trailing signature / missing signature). This is idempotent for
        # monitor/wake commands; brew/power commands are single-shot by nature
        # and the machine's strict parser is the natural dedupe.
        if self._cmd_property == "data_request":
            attempts = [
                ("data_request", False),  # legacy shape (Uchomar's millcore, #34)
                ("data_request", True),  # with app_id (lodzen's millcore, #10)
            ]
        elif self._cmd_property == "app_data_request":
            attempts = [
                ("app_data_request", True),  # Eletta: with app_id
            ]
        else:
            # Unknown model: try all combinations
            attempts = [
                ("app_data_request", True),
                ("data_request", False),
                ("data_request", True),
            ]

        sent_any = False
        last_error: Exception | None = None
        for attempt_idx, (prop_name, include_app_id) in enumerate(attempts):
            _LOGGER.debug(
                "send_command: trying %s (app_id=%s, cached=%s) cmd=%s",
                prop_name,
                include_app_id,
                self._cmd_property,
                ecam_bytes.hex(),
            )
            b64 = self._build_packet(ecam_bytes, include_app_id=include_app_id)
            try:
                resp = self._session.post(
                    f"{self._ayla_ads}/apiv1/dsns/{dsn}/properties/{prop_name}/datapoints.json",
                    json={"datapoint": {"value": b64}},
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
            except requests.RequestException as err:
                last_error = err
                continue
            if resp.status_code == 201:
                _LOGGER.info("Command sent via %s (app_id=%s): %s", prop_name, include_app_id, ecam_bytes.hex())
                # Same property listed twice (data_request family): keep
                # sending the remaining shape — see the attempts rationale.
                if not any(p == prop_name for p, _ in attempts[attempt_idx + 1 :]):
                    return True
                sent_any = True
                continue
            if resp.status_code == 404:
                _LOGGER.debug("send_command: %s returned 404, trying next", prop_name)
                # 404 proves this property doesn't exist — cache the other one
                if prop_name == "app_data_request" and not self._cmd_property:
                    self._cmd_property = "data_request"
                    _LOGGER.info("Detected command property: data_request (from 404 on app_data_request)")
                continue
            # Non-404 error → retryable failure
            _LOGGER.error(
                "send_command: %s returned HTTP %d: %s", prop_name, resp.status_code, sanitize(resp.text[:200])
            )
            last_error = resp

        if sent_any:
            return True
        if last_error is not None:
            raise DeLonghiApiError(f"send_command failed: {last_error}")
        raise DeLonghiUnsupportedError(
            "No valid command property found (all endpoints returned 404) — this model does not expose this command"
        )

    def ping_connected(self, dsn: str) -> bool:
        """Announce an app session so the machine pushes fresh data.

        Two property families exist in the wild:

        - ``app_device_connected`` (Eletta & co): base64 of a big-endian
          unix timestamp, with or without the app signature appended.
        - ``device_connected`` (PrimaDonna Soul / millcore, doc
          ecam-lan-protocol §7.5): a **bare unix timestamp string**, no
          base64, no signature.

        A full 404 round disables further attempts for one hour instead of
        forever: property templates can be missing right after boot, and
        the old permanent lock-out is what made Soul machines deaf to
        commands (issue #50).
        """
        if self._ping_supported is False and time.monotonic() < self._ping_retry_after:
            _LOGGER.debug("ping_connected: skipped (no property accepted yet)")
            return False

        ts = struct.pack(">I", int(time.time()))
        headers = self._headers()

        attempts = [
            ("app_device_connected/app_id", base64.b64encode(ts + APP_SIGNATURE).decode()),
            ("app_device_connected/bare", base64.b64encode(ts).decode()),
            ("device_connected/soul", str(int(time.time()))),
        ]
        for label, value in attempts:
            prop = label.split("/")[0]
            _LOGGER.debug("ping_connected: trying %s", label)
            resp = self._session.post(
                f"{self._ayla_ads}/apiv1/dsns/{dsn}/properties/{prop}/datapoints.json",
                json={"datapoint": {"value": value}},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code == 201:
                self._ping_supported = True
                _LOGGER.debug("ping_connected: success (%s)", label)
                return True
            if resp.status_code == 404:
                _LOGGER.debug("ping_connected: %s returned 404, trying next", label)
                continue
            raise DeLonghiApiError(f"Ping failed: HTTP {resp.status_code}")

        # No property family accepted a datapoint — back off, retry in 1 h.
        self._ping_supported = False
        self._ping_retry_after = time.monotonic() + 3600
        _LOGGER.info(
            "ping_connected: neither app_device_connected nor device_connected exists on this model; retrying in 1 h"
        )
        return False

    # Pre-built monitor commands. 0x84 = "refresh app id" (accepted by many
    # models); the opcode that actually forces a fresh monitor publish on
    # the data_request/millcore family is 0x75 (doc §7.3, measured 1-2 s).
    _MONITOR_CMD = bytes.fromhex("0d07840f03025640")
    _MONITOR_CMD_MILLCORE = bytes.fromhex("0d05750fda25")

    def monitor_command(self) -> bytes:
        """ECAM bytes that force a fresh monitor publish on this family."""
        if self._cmd_property == "data_request":
            return self._MONITOR_CMD_MILLCORE
        return self._MONITOR_CMD

    def request_monitor(self, dsn: str) -> bool:
        """Force the machine to publish a fresh monitor frame."""
        return self.send_command(dsn, self.monitor_command())

    def brew(self, dsn: str, recipe_ecam: bytes) -> bool:
        """Send a brew command."""
        return self.send_command(dsn, recipe_ecam)

    @staticmethod
    def _active_profile_from_d286(raw: bytes) -> int | None:
        """Decode the active profile slot (1-5) from a d286 payload.

        Issue #146 (Eletta Explore ECAM450.65.S, measured frame by frame):
        on the full-length payload the active slot is ``raw[9]``, zero-based
        (0=slot 1 … 4=slot 5), while ``raw[4]`` stays constant at 3 whatever
        profile is selected on the touchscreen — reading it always reported
        "profile 3". Short/legacy payloads that do not reach byte 9 keep the
        historical ``raw[4]`` reading when it holds a plausible slot.
        """
        if len(raw) > 9 and 0 <= raw[9] <= 4:
            return raw[9] + 1
        if len(raw) > 4 and 1 <= raw[4] <= 5:
            return raw[4]
        return None

    def get_status(self, dsn: str) -> dict[str, Any]:
        """Get machine status from monitor property (MonitorDataV2 format)."""
        result: dict[str, Any] = {
            "status": "UNKNOWN",
            "machine_state": "Unknown",
            "alarms": [],
            "profile": 0,
            # Always present (issue #47): None when no monitor frame was read,
            # so downstream ``.get("monitor_ts")`` never has to guess.
            "monitor_ts": None,
        }

        try:
            props = self.get_properties(
                dsn,
                names=["app_device_status", "d302_monitor_machine", "d302_monitor", "d286_mach_sett_profile"],
            )

            result["status"] = props.get("app_device_status", {}).get("value", "UNKNOWN")

            # Active profile from the cloud settings property, read on the
            # LIGHT cycle (every poll) instead of waiting for the 10-min full
            # refresh. This is what makes machine-side (touchscreen) profile
            # changes visible within ~60 s; the monitor byte cannot play
            # this role — it reports the last-brewed profile.
            d286 = props.get("d286_mach_sett_profile", {}).get("value")
            if d286:
                try:
                    active = self._active_profile_from_d286(base64.b64decode(d286))
                    if active is not None:
                        result["active_profile"] = active
                except (ValueError, IndexError):
                    pass

            has_d302 = "d302_monitor_machine" in props
            has_d302_legacy = "d302_monitor" in props
            monitor = props.get("d302_monitor_machine", props.get("d302_monitor", {}))
            monitor_val = monitor.get("value")
            _LOGGER.debug(
                "get_status: cloud=%s, d302_monitor_machine=%s, d302_monitor=%s, monitor_val=%s",
                result["status"],
                has_d302,
                has_d302_legacy,
                "present" if monitor_val else "absent",
            )
            if monitor_val:
                raw = base64.b64decode(monitor_val)
                result["monitor_raw"] = raw.hex()
                result.update(self._parse_monitor_v2(raw))
                _LOGGER.debug(
                    "get_status: machine_state=%s, alarms=%s, profile=%d",
                    result.get("machine_state", "?"),
                    [a["name"] for a in result.get("alarms", [])],
                    result.get("profile", 0),
                )
        except (DeLonghiApiError, KeyError, ValueError) as err:
            # Everything degrades to defaults here: the monitor may be
            # legitimately absent, and transport failures never surface as
            # raw requests exceptions — get_properties' @_retry decorator
            # converts an exhausted backoff into DeLonghiApiError, which
            # this handler swallows too. So get_status ALWAYS returns a
            # dict (status=UNKNOWN on failure); the coordinator's outage
            # detection (#46 retry → UpdateFailed) therefore lives on the
            # full-refresh get_properties call, not on this method.
            # DeLonghiAuthError is deliberately not caught: it must reach
            # the coordinator so HA opens the reauth flow.
            _LOGGER.debug("Status/monitor parse error: %s", err)

        return result

    @staticmethod
    def _parse_monitor_v2(raw: bytes) -> dict[str, Any]:
        """Parse MonitorDataV2 binary data.

        Byte layout — the header command byte [2] selects the family:

        0x75 frames (Striker/Eletta Explore, issue #146 measurements):
        [0-3]  Header (0xD0, len, 0x75, flags)
        [4]    Attached accessory (0=nothing, 1=hot water spout,
               2=hot milk carafe, 4=milk carafe in Clean position,
               6=cold milk carafe) — NOT a profile
        [5-6]  Switch bits ([5] bit 3 = drip tray removed, bit 4 = water
               tank removed; the alarm word does not carry the tray)

        0xA4 frames (millcore family, layout as historically decoded):
        [0-3]  Header (0xD0, len, 0xA4, flags)
        [4]    Active profile
        [5-6]  Accessory/switch bits

        Common to both:
        [7]    Alarm byte 0 (bits 0-7)
        [8]    Alarm byte 1 (bits 8-15)
        [9]    Machine state (0=off, 6=heating, 7=ready, 3=brewing)
        [10]   Action code (beverage being dispensed, cremalink naming)
        [11]   Progress (0-100 while dispensing)
        [12]   Alarm byte 2 (bits 16-23)
        [13]   Alarm byte 3 (bits 24-31)
        [14+]  Additional data + timestamp — the trailer is
               ``[CRC-16 2 bytes][unix timestamp BE 4 bytes]``. Verified on the
               two real captures in the test suite (millcore dump of issues
               #3/#10 *and* a live Eletta Explore frame): ``_crc16(raw[:-6])``
               reproduces the two CRC bytes exactly, and the last 4 bytes
               decode to the date each frame was captured (assumed UTC — the
               CRC proves the structure, not the timezone; see
               :meth:`monitor_timestamp`). Exposed as ``monitor_ts``.
        """
        from .const import ALARMS, MACHINE_STATES

        result: dict[str, Any] = {"alarms": [], "machine_state": "Unknown", "profile": 0, "monitor_ts": None}

        if len(raw) < 14:
            return result

        _LOGGER.debug("Monitor raw: %s", raw.hex())
        if raw[2] == 0x75:
            # Issue #146: on 0x75 frames byte [4] is the attached accessory,
            # not a profile — exposing it as ``profile`` made the coordinator
            # fallback report e.g. "profile 1" whenever the hot water spout
            # was attached. No profile is known from this frame: keep 0 so
            # the cloud d286 value stays the only source.
            result["accessory"] = raw[4]
            result["profile"] = 0
        else:
            result["profile"] = raw[4]

        # Machine state
        state_val = raw[9]
        result["machine_state"] = MACHINE_STATES.get(state_val, f"Unknown ({state_val})")

        # Dispensing detail (cremalink naming): which action is running and
        # how far along it is — what the reporter of #42 wants to see live.
        result["action"] = raw[10]
        result["progress"] = raw[11]

        # 32-bit alarm word from 4 bytes
        alarm_word = (raw[7] & 0xFF) | ((raw[8] & 0xFF) << 8) | ((raw[12] & 0xFF) << 16) | ((raw[13] & 0xFF) << 24)

        # Issue #145: on DL-millcore (PrimaDonna Soul) a descale reports
        # state 4 ("Error") for the whole program — all 110 frames of the
        # reporter's capture, state 5 never appears — while the action byte
        # counts the descale steps (2 → 66). The Descale Needed alarm (bit
        # 2) covers the early steps but clears before the program ends, so
        # neither signal alone spans the cycle; together they do: a running
        # step counter (action != 0) plus either the alarm or a step value
        # past any beverage action. A plain fault frame (action 0) keeps
        # reading "Error", and _pre_brew_check refuses brews in both states.
        if state_val == 4 and raw[10] != 0 and (alarm_word & (1 << 2) or raw[10] >= 20):
            result["machine_state"] = "Descaling"

        if raw[2] == 0x75 and raw[5] & 0x08:
            # Issue #146: a removed drip tray only shows up as switch bit 3
            # of byte [5] on 0x75 frames; the alarm word itself stays clear,
            # so "Drip Tray Missing" (bit 11) never fired. Synthesise it.
            alarm_word |= 1 << 11

        active_alarms: list[dict[str, Any]] = []
        for bit, meta in ALARMS.items():
            if alarm_word & (1 << bit):
                active_alarms.append({"bit": bit, **meta})

        if active_alarms:
            _LOGGER.debug(
                "Monitor alarms: word=0x%08X, active=[%s]",
                alarm_word,
                ", ".join(f"bit{a['bit']}:{a['name']}" for a in active_alarms),
            )

        result["alarms"] = active_alarms
        result["alarm_word"] = alarm_word
        result["monitor_ts"] = DeLonghiApi.monitor_timestamp(raw)
        return result

    # MonitorDataV2 frames always start with 0xD0 (see _parse_monitor_v2).
    # Used to disambiguate base64 vs hex when both decode.
    _MONITOR_HEADER: int = 0xD0
    _MONITOR_MIN_LEN: int = 14

    # Plausible unix-clock window for the monitor trailer. Lower bound is
    # 2020-09 (well after any shipped firmware), upper bound matches
    # ``lan.NON_WALLCLOCK_TIME1_THRESHOLD``: above it the 4 bytes are an
    # uptime counter, not a date.
    _MONITOR_TS_MIN: int = 1_600_000_000
    _MONITOR_TS_MAX: int = 5_000_000_000

    @staticmethod
    def monitor_timestamp(raw: bytes | None) -> int | None:
        """Extract the unix timestamp (last 4 bytes, big-endian) of a MonitorDataV2 frame.

        Structure — ``[payload…][CRC-16 2 bytes][timestamp BE 4 bytes]`` — is
        verified on *both* real captures the test suite carries, so it holds on
        the two model families that matter for issue #47:

        * millcore ``d302_monitor`` dump of issues #3/#10
          (``properties_primadonna_soul_real.json``): trailer ``69ceb82b`` is
          2026-04-02, the day the dump was taken;
        * the live Eletta Explore (striker) frame of ``tests/test_monitor.py``:
          trailer ``6ad0aae1`` is 2026-10-15, again the capture date.

        In both, ``_crc16(raw[:-6])`` reproduces the two bytes at ``[-6:-4]``
        byte for byte — the trailer really is CRC + clock and not a coincidence.

        What is *not* proven is the timezone: the value is treated as UTC (the
        confirmation tolerates ``POWER_CONFIRM_CLOCK_SKEW`` seconds of skew).
        If a firmware were ever found stamping local time, the tolerance plus
        the state gate of the confirmation absorb it — the clock witness alone
        is never the whole story.

        Returns ``None`` when the trailer is absent or illogical: frame too
        short to carry one, an all-zero tail (synthetic fixtures), an all-ones
        filler, or a counter outside the plausible wall-clock range. A ``None``
        here is *not* an error — it only means this frame carries no clock
        witness, so the power-on confirmation (issue #47) will not treat it as
        an answer to POWER_ON.
        """
        if raw is None or len(raw) < 18:  # 14 payload + 2 CRC + 4 timestamp
            return None
        ts = int.from_bytes(raw[-4:], "big")
        if ts == int.from_bytes(APP_SIGNATURE, "big"):  # 0x204035EF: app_id tail
            # Command-echo style frames append the app signature *after* the
            # timestamp, so the clock sits one slot earlier.
            ts = int.from_bytes(raw[-8:-4], "big")
        if ts == 0xFFFFFFFF:  # all-ones filler, never a date
            return None
        if DeLonghiApi._MONITOR_TS_MIN <= ts <= DeLonghiApi._MONITOR_TS_MAX:
            return ts
        return None

    @staticmethod
    def decode_monitor_payload(value: Any) -> bytes | None:
        """Decode a monitor datapoint value into raw MonitorDataV2 bytes.

        Accepts every encoding seen in the wild for the ``d302_monitor`` /
        ``d302_monitor_machine`` datapoints:

        - ``bytes``/``bytearray`` — already raw (unit tests, LAN decrypt)
        - base64 ``str`` — what the Ayla cloud returns (``get_status``)
        - hex ``str`` — what LAN datapoint dumps show (issue #10 logs)

        A string can be valid in *both* text encodings ("0d1784cafebabe" is
        hex and decodes as base64 too), so candidates are ranked: a frame
        that looks like a monitor (length >= 14 and 0xD0 header) wins, then
        any candidate long enough to parse. Returns ``None`` when nothing
        plausible remains — callers must treat that as "no monitor".
        """
        if isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
            return raw if len(raw) >= DeLonghiApi._MONITOR_MIN_LEN else None
        if not isinstance(value, str):
            return None

        text = value.strip()
        if not text:
            return None

        candidates: list[bytes] = []
        with contextlib.suppress(binascii.Error, ValueError):
            candidates.append(base64.b64decode(text, validate=True))
        if len(text) % 2 == 0:
            with contextlib.suppress(ValueError):
                candidates.append(bytes.fromhex(text))

        for candidate in candidates:
            if len(candidate) >= DeLonghiApi._MONITOR_MIN_LEN and candidate[0] == DeLonghiApi._MONITOR_HEADER:
                return candidate
        for candidate in candidates:
            if len(candidate) >= DeLonghiApi._MONITOR_MIN_LEN:
                return candidate
        return None

    @classmethod
    def parse_monitor_hex(cls, monitor_hex: str | bytes) -> dict[str, Any]:
        """Parse a monitor datapoint (hex or base64 text) into a status dict.

        Factored out of :meth:`get_status` so the coordinator can run the
        *same* parser over the monitor the machine pushes on the LAN socket
        (issue #50: the cloud monitor only refreshes while the Coffee Link
        app is open, so cloud-only state is stale on DL-millcore models).
        Accepts raw ``bytes`` too — see :meth:`decode_monitor_payload`.

        Raises:
            ValueError: the payload is not a decodable monitor frame.
        """
        raw = cls.decode_monitor_payload(monitor_hex)
        if raw is None:
            raise ValueError("monitor payload is not a decodable MonitorDataV2 frame")
        result = cls._parse_monitor_v2(raw)
        result["monitor_raw"] = raw.hex()
        return result

    @classmethod
    def parse_monitor_value(cls, value: Any) -> dict[str, Any] | None:
        """Tolerant wrapper around :meth:`parse_monitor_hex`.

        Returns ``None`` instead of raising when the value cannot be parsed,
        so a malformed LAN datapoint can never break a refresh cycle.
        """
        try:
            return cls.parse_monitor_hex(value)
        except (TypeError, ValueError, binascii.Error):
            return None

    def get_counters(self, dsn: str) -> dict[str, Any]:
        """Get counters (fetches properties)."""
        return self.parse_counters(self.get_properties(dsn))

    def parse_counters(self, props: dict[str, Any]) -> dict[str, Any]:
        """Get beverage counters, maintenance stats, and JSON sub-counters.

        Models differ in two ways:

        1. **Total beverage property**: Eletta Explore exposes `d701_tot_bev_b`
           (the total). PrimaDonna Soul splits it into `d700_tot_bev_b` (black),
           `d701_tot_bev_bw` (black+white) and `d703_tot_bev_w` (white —
           milk-only drinks; it tracked `d715` hot milk exactly across five
           weekly pushes in #112, so the `_w` is white, not water).

        2. **d702 / d733-d740 shape**: on Eletta these are *JSON aggregates*
           with sub-keys like `tot_custom_b_bw`. On PrimaDonna Soul they are
           *individual integer counters* with completely different semantics
           (d733=taste_espressi, d734=taste_coffee, etc.) and the custom
           beverage total lives in its own property `d741_tot_custom_b_bw`.

           We detect the shape at runtime: strings that start with `{` are
           parsed as JSON, everything else is treated as a direct integer
           named after the raw property key.
        """

        # Dump raw counter properties for debugging model differences
        for name in sorted(props):
            if name.startswith(("d70", "d71", "d72", "d73", "d74", "d55", "d51", "d58")):
                val = props[name].get("value")
                if val is not None:
                    _LOGGER.debug("Counter property %s = %s", name, str(val)[:200])

        counters: dict[str, Any] = {}
        # Issue #135 — provenance. Each counter key records the property (or
        # properties, for a computed total) its value came from, so the sensor
        # can report the age of *its own* source rather than borrowing the
        # freshest timestamp on the machine. A global "newest counter property"
        # would show a two-minute-old age on a counter whose property last moved
        # a week ago — the exact mistake #112 asks us not to make.
        sources: dict[str, list[str]] = {}

        def note(counter_key: str, prop_name: str) -> None:
            sources.setdefault(counter_key, []).append(prop_name)

        # --- Simple integer counters ---
        counter_map: dict[str, str] = {
            # Totals — Eletta has d701_tot_bev_b; PrimaDonna has d700 / d701_bw / d703.
            # The d703 key keeps its historical name so existing entity ids and
            # automations survive; the sensor label says "white" (see above).
            "d700_tot_bev_b": "total_black_beverages",
            "d701_tot_bev_b": "total_beverages",
            "d701_tot_bev_bw": "total_bw_beverages",
            "d703_tot_bev_w": "total_water_beverages",
            "d704_tot_bev_espressi": "total_espressos",
            # Individual drinks
            "d705_tot_id1_espr": "espresso",
            "d706_tot_id2_coffee": "coffee",
            "d707_tot_id3_long": "long_coffee",
            "d708_tot_id5_doppio_p": "doppio",
            "d709_id6_americano": "americano",
            "d710_tot_id7_capp": "cappuccino",
            "d711_id8_lattmacc": "latte_macchiato",
            "d712_id9_cafflatt": "caffe_latte",
            "d713_id10_flatwhite": "flat_white",
            "d714_id11_esprmacc": "espresso_macchiato",
            "d715_id12_hotmilk": "hot_milk",
            "d716_id13_cappdoppio_p": "cappuccino_doppio",
            "d717_id15_caprev": "cappuccino_mix",
            "d718_id16_hotwater": "hot_water",
            "d719_id22_tea": "tea",
            "d720_tot_id23_coffee_pot": "coffee_pot",
            # PrimaDonna Soul extras (d721-d748 observed in #3 jostrasser log)
            "d727_id24_cortado": "cortado",
            "d728_id25_long_black": "long_black",
            "d729_id26_travel_mug": "travel_mug",
            "d730_tot_id27_brew_over_ice": "brew_over_ice",
            "d731_pregr_coff_cnt": "preground_brews",
            "d741_tot_custom_b_bw": "usage_tot_custom_b_bw",
            "d742_tot_bev_no_original": "beverages_modified",
            "d747_bev_abort_cnt": "beverages_aborted",
            "d748_bev_2x_cnt": "beverages_doubled",
            # Maintenance
            "d551_cnt_coffee_fondi": "grounds_count",
            "d552_cnt_calc_tot": "descale_count",
            "d553_water_tot_qty": "total_water_ml",
            "d510_ground_cnt_percentage": "grounds_percentage",
            "d513_percentage_usage_fltr": "filter_percentage",
            "d554_cnt_filter_tot": "filter_replacements",
            "d555_water_filter_qty": "water_through_filter_ml",
            # d550_water_calc_qty is a weighted internal value (water × hardness)
            # for descale calculation, NOT actual mL — excluded in favor of descale_progress
            "d557_milk_cln_cnt": "milk_clean_count",
            "d558_bev_cnt_desc_on": "beverages_since_descale",
        }
        # DL-millcore (PrimaDonna Soul) per-drink property names lie (#112).
        # Controlled drinks across five weekly pushes proved: Cappuccino Mix
        # increments d718_id16_hotwater (exactly tracking d701_bw), hot water
        # increments d719_id22_tea (and d702 other), and d717_id15_caprev
        # never moves. Whether an actual tea also lands in d719 is untested,
        # so on this shape d719 feeds hot_water and tea stays unavailable
        # rather than claiming hot waters are teas. Other shapes (Eletta)
        # keep the name-based mapping — no equivalent measurement there.
        # The split totals are the shape marker: d700 + d701_bw only exist
        # on the PrimaDonna layout.
        if "d700_tot_bev_b" in props and "d701_tot_bev_bw" in props:
            counter_map.pop("d717_id15_caprev", None)
            counter_map["d718_id16_hotwater"] = "cappuccino_mix"
            counter_map["d719_id22_tea"] = "hot_water"
        for prop_name, friendly in counter_map.items():
            if prop_name in props:
                val = props[prop_name].get("value")
                if val is not None:
                    try:
                        counters[friendly] = int(val)
                    except (ValueError, TypeError):
                        counters[friendly] = val
                    note(friendly, prop_name)

        # --- JSON aggregates (Eletta only) ---
        # On PrimaDonna Soul these same d7xx properties are individual integer
        # counters with different names (e.g. d733_taste_espressi vs
        # d733_tot_bev_counters). We check the shape at runtime — only parse as
        # JSON if the value actually is one.
        json_props: dict[str, str] = {
            "d702_tot_bev_other": "other",
            "d733_tot_bev_counters": "mug",
            "d734_tot_bev_usage": "usage",
            "d735_iced_bev": "iced",
            "d736_mug_bev": "mug_bev",
            "d737_mug_iced_bev": "mug_iced",
            "d738_cold_brew_bev": "cold_brew",
            "d739_taste_bev": "taste",
            "d740_water_qty_bev": "water_qty",
        }
        for prop_name, prefix in json_props.items():
            if prop_name in props:
                val = props[prop_name].get("value")
                if val and isinstance(val, str) and val.startswith("{"):
                    try:
                        data = json.loads(val)
                        for key, v in data.items():
                            try:
                                counters[f"{prefix}_{key}"] = int(v)
                            except (ValueError, TypeError):
                                counters[f"{prefix}_{key}"] = v
                            # The whole JSON blob is one datapoint: every
                            # sub-counter inherits that property's stamp.
                            note(f"{prefix}_{key}", prop_name)
                    except json.JSONDecodeError:
                        pass

        # --- d702 fallback: direct integer on PrimaDonna ---
        # The Eletta d702_tot_bev_other is JSON; PrimaDonna stores it as an
        # integer ("other" category count). Expose as other_tot_bev_other so
        # the existing "Coffee Other Beverages" sensor lights up.
        if "other_tot_bev_other" not in counters and "d702_tot_bev_other" in props:
            raw = props["d702_tot_bev_other"].get("value")
            if raw is not None:
                with contextlib.suppress(ValueError, TypeError):
                    counters["other_tot_bev_other"] = int(raw)
                    note("other_tot_bev_other", "d702_tot_bev_other")

        # --- Descale progress (Eletta only — reads d580_service_parameters) ---
        # PrimaDonna Soul has no d580 and exposes no descale-progress proxy:
        # d558 (beverages_since_descale) is a descale-warning counter (#112).
        if "d580_service_parameters" in props:
            val = props["d580_service_parameters"].get("value")
            if val and isinstance(val, str) and val.startswith("{"):
                try:
                    svc = json.loads(val)
                    calc_qty = int(svc.get("last_4_water_calc_qty", 0))
                    threshold = int(svc.get("last_4_calc_threshold", 1))
                    descale_status = int(svc.get("descale_status", 0))
                    if threshold > 0:
                        counters["descale_progress"] = min(round(calc_qty / threshold * 100), 100)
                        note("descale_progress", "d580_service_parameters")
                    counters["descale_status"] = descale_status
                    note("descale_status", "d580_service_parameters")
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass

        # --- Bean system usage counters (d721-d726 / id200-id205) ---
        # PrimaDonna Soul tracks how often each bean profile has been used.
        bean_map = {
            "d721_id200_bs_1": 1,
            "d722_id201_bs_2": 2,
            "d723_id202_bs_3": 3,
            "d724_id203_bs_4": 4,
            "d725_id204_bs_5": 5,
            "d726_id205_bs_6": 6,
        }
        for prop_name, bs_id in bean_map.items():
            if prop_name in props:
                val = props[prop_name].get("value")
                if val is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        counters[f"bean_system_{bs_id}_uses"] = int(val)
                        note(f"bean_system_{bs_id}_uses", prop_name)

        # --- Computed total — sum all beverage categories ---
        # Real user data (issue #3) proves d700 and d701_bw are SEPARATE on PrimaDonna:
        #   jostrasser: d700=4827(black), d701_bw=34(milk), d702=916(other), d703=3(white)
        #   lodzen:     d700=52(black),   d701_bw=15(milk), d702=0(other),   d703=8(white)
        # Eletta: d701_tot_bev_b is THE total (no d700 property exists).
        if "total_beverages" in counters:
            # Eletta: d701 is the total; water is separate.
            total_parts = ["total_beverages", "total_water_beverages"]
        else:
            # PrimaDonna: d700(black) + d701_bw(with milk) + d703(white).
            total_parts = ["total_black_beverages", "total_bw_beverages", "total_water_beverages"]
        computed_total = 0
        has_parts = False
        part_sources: list[str] = []
        for key in total_parts:
            val = counters.get(key)
            if isinstance(val, int):
                computed_total += val
                has_parts = True
                part_sources.extend(sources.get(key, []))
        # Include "other" category if the sensor has a numeric value.
        # ``or`` (not an isinstance test) is the pre-existing rule: a zero
        # ``other_tot_bev_other`` falls through to ``other_other``, and the
        # provenance has to follow whichever one actually fed the sum.
        other = counters.get("other_tot_bev_other") or counters.get("other_other")
        if isinstance(other, int):
            computed_total += other
            has_parts = True
            other_key = "other_tot_bev_other" if counters.get("other_tot_bev_other") else "other_other"
            part_sources.extend(sources.get(other_key, []))
        if has_parts:
            counters["computed_total"] = computed_total
            sources["computed_total"] = part_sources
            # On PrimaDonna there's no d701_tot_bev_b, so "Total Beverages"
            # would be permanently blank. Alias computed_total into it so the
            # existing sensor shows a meaningful value everywhere.
            if "total_beverages" not in counters:
                counters["total_beverages"] = computed_total
                sources["total_beverages"] = part_sources

        self._counter_sources = sources
        return counters

    def get_counter_sources(self) -> dict[str, list[str]]:
        """Which Ayla property fed each counter key (issue #135).

        Populated by ``parse_counters``, same read-after-parse pattern as
        ``parse_available_beverages`` / ``get_custom_recipe_names``. Empty
        before the first parse.
        """
        return dict(getattr(self, "_counter_sources", {}))

    def parse_counter_freshness(self, props: dict[str, Any]) -> dict[str, str]:
        """Newest-deferrable timestamp per counter key (issue #135).

        Ayla stamps every property with ``data_updated_at`` — when the *cloud*
        last took that value. On DL-millcore the machine pushes its counter
        batch once a week (issue #112), so this is the only honest answer to
        "how old is this number". Returned as UTC ISO so the sensor can age it.

        A counter is only as fresh as its stalest contributing property: the
        PrimaDonna total is a sum, and one lagging addend makes the sum lag.
        A counter whose provenance includes a property with no readable stamp
        gets no entry at all — an unknown age beats a wrong one, because a
        user will read either as fact.
        """
        freshness: dict[str, str] = {}
        for counter_key, prop_names in getattr(self, "_counter_sources", {}).items():
            stamps: list[datetime] = []
            for prop_name in prop_names:
                raw = (props.get(prop_name) or {}).get("data_updated_at")
                stamp = _parse_ayla_timestamp(raw)
                if stamp is None:
                    stamps = []
                    break
                stamps.append(stamp)
            if stamps:
                freshness[counter_key] = min(stamps).isoformat()
        return freshness

    def brew_beverage(
        self, dsn: str, beverage_key: str, profile: int = 2, status: dict[str, Any] | None = None
    ) -> bool:
        """Brew a beverage by converting stored recipe to brew command.

        Thin wrapper: build the command, then push it through the cloud.
        Callers that can deliver over the LAN socket (see
        ``coordinator.async_brew``) should use :meth:`build_brew_command` +
        their own transport instead, so the machine is not left waiting on a
        cloud ``data_request`` it ignores (issue #50).

        Args:
            dsn: Device serial number.
            beverage_key: Beverage identifier (e.g. "espresso").
            profile: User profile number (1-5, default 2).
            status: Optional pre-fetched status dict used for the pre-brew
                safety check (lets the caller inject LAN-corrected state
                instead of a second, stale cloud read).
        """
        return self.send_command(dsn, self.build_brew_command(dsn, beverage_key, profile, status))

    def build_brew_command(
        self, dsn: str, beverage_key: str, profile: int = 2, status: dict[str, Any] | None = None
    ) -> bytes:
        """Build the ECAM brew command for a beverage — do not send it.

        Universal conversion verified against 9 MITM captures:
        - Normal drinks: all recipe params except VISIBLE(25)
        - Iced drinks: exclude COFFEE/MILK/HOT_WATER quantities
        - Cold brew: exclude quantities, add ICED=3 + INTENSITY
        - Always append RINSE(39)=1 and profile_save byte

        Args:
            dsn: Device serial number.
            beverage_key: Beverage identifier (e.g. "espresso").
            profile: User profile number (1-5, default 2).
            status: Optional pre-fetched status dict for the pre-brew check.
        """
        _LOGGER.debug("brew_beverage: fetching all properties for %s", dsn)
        props = self.get_properties(dsn)

        # Log all recipe properties for diagnostic
        rec_props = [n for n in props if "_rec_" in n]
        _LOGGER.debug(
            "brew_beverage: %d total properties, %d recipe props: %s",
            len(props),
            len(rec_props),
            rec_props[:15],
        )

        # Try the selected profile first, then fall back to any profile.
        # Two naming conventions:
        #   Eletta Explore:  d302_rec_{profile}_{key}   → match "_rec_{profile}_{key}"
        #   PrimaDonna Soul: d{num}_{profile}_rec_{key}  → match "_{profile}_rec_{key}"
        recipe_prop: dict[str, Any] | None = None
        targets = [
            f"_rec_{profile}_{beverage_key}",  # Eletta: _rec_2_espresso
            f"_{profile}_rec_{beverage_key}",  # PrimaDonna: _2_rec_espresso
        ]
        for name, prop in props.items():
            if prop.get("value") and any(t in name for t in targets):
                val = prop["value"]
                if isinstance(val, str) and not val.startswith("{"):
                    _LOGGER.debug("brew_beverage: profile %d match: %s", profile, name)
                    recipe_prop = prop
                    break

        if not recipe_prop:
            _LOGGER.debug("brew_beverage: no profile %d match, trying fallback", profile)
            # Fallback: try other profiles, then default (no profile)
            for name, prop in props.items():
                if not prop.get("value") or not isinstance(prop["value"], str) or prop["value"].startswith("{"):
                    continue
                if name.endswith(f"_rec_{beverage_key}"):
                    _LOGGER.debug("brew_beverage: fallback match (default/other profile): %s", name)
                    recipe_prop = prop
                    break
                for p in range(1, 6):  # Profiles 1-5
                    if p == profile:
                        continue
                    if f"_rec_{p}_{beverage_key}" in name or f"_{p}_rec_{beverage_key}" in name:
                        _LOGGER.debug("brew_beverage: fallback match (profile %d): %s", p, name)
                        recipe_prop = prop
                        break
                if recipe_prop:
                    break

        if not recipe_prop:
            _LOGGER.error(
                "brew_beverage: recipe NOT FOUND for '%s' (profile %d). Available recipe props: %s",
                beverage_key,
                profile,
                rec_props,
            )
            raise DeLonghiApiError(f"Recipe not found for {beverage_key} (tried profile {profile} + fallback)")

        try:
            recipe_data = base64.b64decode(recipe_prop["value"])
        except (ValueError, base64.binascii.Error) as err:
            raise DeLonghiApiError(f"Cannot decode recipe for {beverage_key}: {err}") from err

        _LOGGER.debug(
            "brew_beverage: recipe for %s = %d bytes: %s",
            beverage_key,
            len(recipe_data),
            recipe_data.hex(),
        )

        if len(recipe_data) < 8:
            raise DeLonghiApiError(f"Recipe {beverage_key} too short: {len(recipe_data)} bytes")

        # Pre-brew checks: alarms and accessory
        self._pre_brew_check(dsn, recipe_data, beverage_key, status)

        # Ping machine to ensure push channel is active (app does this before every brew)
        try:
            self.ping_connected(dsn)
        except (DeLonghiApiError, DeLonghiAuthError):
            _LOGGER.debug("brew_beverage: pre-brew ping failed, sending command anyway")

        # Detect iced beverages by name prefix. Coverage:
        # - ``i_*``                 — Eletta Iced family (drink_ids 50-57)
        # - ``mi_*``                — legacy mug-iced prefix kept for safety
        # - ``over_ice*``           — ``over_ice_espr`` (drink_id 57)
        # - ``mug_i_*``             — Mug Cold family (drink_ids 100-107)
        # - ``brew_over_ice``       — drink_id 27, lone exception (key starts
        #                             with ``brew_`` so prefix tuples miss it)
        is_iced = beverage_key.startswith(("i_", "mi_", "over_ice", "mug_i_")) or beverage_key == "brew_over_ice"
        is_cold_brew = "_cb_" in beverage_key
        brew_cmd = self._recipe_to_brew_command(
            recipe_data,
            is_iced=is_iced,
            is_cold_brew=is_cold_brew,
            profile=profile,
            action_byte=self._brew_action_byte(),
        )
        _LOGGER.info(
            "Brew command built for %s (profile=%d, iced=%s, cold=%s): %s",
            beverage_key,
            profile,
            is_iced,
            is_cold_brew,
            brew_cmd.hex(),
        )
        return brew_cmd

    # Beverage name → ID mapping for custom brew — derived from the single
    # source of truth (const.BEVERAGES) so the two can never diverge again;
    # the hand-maintained list was missing most drinks and used "coffee"
    # where discovery exposes "regular" (audit m5). The explicit "coffee"
    # alias is kept so existing service callers keep working.
    _BEVERAGE_IDS: dict[str, int] = {
        **{key: int(meta["drink_id"]) for key, meta in BEVERAGES.items() if "drink_id" in meta},
        "coffee": 2,
        "latte_macch": 8,
        "espr_macch": 11,
        "espr_macchiato": 11,
        "capp_doppio": 13,
        "capp_doppio_pl": 13,
        "capp_reverse": 15,
        "latte_macchiato": 8,
        "caffe_latte": 9,
        "flat_white": 10,
        "espresso_macchiato": 11,
    }

    # Accessory required per beverage type (2=Latte Crema Hot)
    _BEVERAGE_ACCESSORY: dict[str, int] = {
        "cappuccino": 2,
        "latte_macchiato": 2,
        "caffe_latte": 2,
        "flat_white": 2,
        "espresso_macchiato": 2,
        "hot_milk": 2,
        "cortado": 2,
    }

    def _brew_action_byte(self) -> int:
        """Action byte for a brew command, scoped to the confirmed firmware.

        Issue #50 / PR #76: the DL-millcore firmware (PrimaDonna Soul, e.g.
        ECAM610.75.MB) ignores the historical ``0x03`` action byte and only
        brews on ``0x01`` — field-validated by ZickzackBob with Coffee Link
        closed. We have NO evidence yet for the Ayla families, so the default
        stays ``0x03`` everywhere else rather than flipping globally (numanx11
        #50). Widen this only with hardware evidence from another family.
        """
        return 0x01 if self._oem_model.startswith("DL-millcore") else 0x03

    def brew_custom(
        self,
        dsn: str,
        beverage: str,
        coffee_qty: int | None = None,
        milk_qty: int | None = None,
        water_qty: int | None = None,
        taste: int = 3,
        milk_froth: int = 2,
        temperature: int = 1,
        profile: int = 1,
    ) -> bool:
        """Brew a custom beverage with specific parameters."""
        bev_id = self._BEVERAGE_IDS.get(beverage)
        if bev_id is None:
            raise DeLonghiApiError(f"Unknown beverage: {beverage}")
        if not 1 <= profile <= 5:
            raise DeLonghiApiError(f"Profile must be 1-5, got {profile}")

        # Build param pairs
        brew_params = bytearray()

        # Accessory
        acc = self._BEVERAGE_ACCESSORY.get(beverage, 0)
        if acc:
            brew_params += bytearray([28, acc])  # ACCESSORIO
            brew_params += bytearray([11, milk_froth])  # MILK_FROTH

        # DUExPER for espresso-type
        if beverage in ("espresso", "doppio"):
            brew_params += bytearray([8, 1 if beverage == "doppio" else 0])

        # Coffee quantity (16-bit)
        if coffee_qty is not None:
            brew_params += bytearray([1, (coffee_qty >> 8) & 0xFF, coffee_qty & 0xFF])

        # Hot water quantity (16-bit)
        if water_qty is not None:
            brew_params += bytearray([15, (water_qty >> 8) & 0xFF, water_qty & 0xFF])

        # IDX_LEN
        brew_params += bytearray([27, 1])

        # Taste
        brew_params += bytearray([2, taste])

        # Milk quantity (16-bit)
        if milk_qty is not None:
            brew_params += bytearray([9, (milk_qty >> 8) & 0xFF, milk_qty & 0xFF])

        # Tea temperature
        if beverage == "tea":
            brew_params += bytearray([13, temperature])

        # RINSE
        brew_params += bytearray([39, 1])

        total = 6 + len(brew_params) + 1 + 2
        body = (
            bytes([0x0D, total - 1, 0x83, 0xF0, bev_id, self._brew_action_byte()])
            + bytes(brew_params)
            + bytes([(profile << 2) | 2])
        )
        brew_cmd = body + self._crc16(body)

        # Pre-brew check (build a fake recipe for accessory check)
        fake_recipe = bytes([0xD0, 0, 0xA6, 0xF0, 1, bev_id, 28, acc, 0, 0])
        self._pre_brew_check(dsn, fake_recipe, beverage)

        # Ping machine to ensure push channel is active
        try:
            self.ping_connected(dsn)
        except (DeLonghiApiError, DeLonghiAuthError):
            _LOGGER.debug("Pre-brew ping failed, sending command anyway")

        _LOGGER.info("Brewing custom %s: %s", beverage, brew_cmd.hex())
        return self.send_command(dsn, brew_cmd)

    # No @_retry here: send_command already carries the retry/backoff logic.
    # Stacking a second @_retry would multiply attempts (up to 9 POSTs) and
    # could replay the command several times (F-API-02).
    @staticmethod
    def build_cancel_command() -> bytes:
        """Build the ECAM 0x8F Cancel Command frame.

        Shared by the cloud path (``cancel_brew``) and the coordinator's
        LAN-first path (issue #159) so both transports carry the exact
        same bytes.
        """
        # len = total(5) - 1 = 4: [0x0D][0x04][0x8F] + CRC(2)
        cancel_body = bytes([0x0D, 0x04, 0x8F])
        return cancel_body + DeLonghiApi._crc16(cancel_body)

    def cancel_brew(self, dsn: str) -> bool:
        """Cancel the current brew/operation. Send ECAM 0x8F Cancel Command."""
        cancel_cmd = self.build_cancel_command()
        _LOGGER.info("Sending CANCEL command to %s", dsn)
        return self.send_command(dsn, cancel_cmd)

    def set_active_profile(self, dsn: str, profile: int) -> bool:  # send_command retries (F-API-02)
        """Set the active profile on the machine.

        Sends ECAM 0xA9 (PROFILE_SELECTION, longshot ``ProfileSelection = 169``)
        with the profile number as single payload byte. The machine also
        uploads its recipes for that profile to the cloud as a side effect,
        which is why this opcode was previously mislabeled READ_RECIPES.

        Framing is the standard ECAM layout verified against the barista
        PROTOCOL and used by every other command in this file (see the brew
        builder): ``[0x0D][len][cmd][0xF0 flags][params][CRC]`` →
        ``0D 06 A9 F0 <profile> CRC``. The previous shape
        (``0D 05 A9 <profile> CRC``) put the profile number in the flags
        byte — not valid ECAM framing.

        Field result (2026-11-18, owner's Eletta Explore ECAM450.65.S):
        the corrected packet is accepted by the cloud (201) but the machine
        ignores it — d286_mach_sett_profile never moved. The opcode is
        documented from BLE captures only (longshot); treat direct profile
        selection as BLE-only. The profile still travels in the
        profile_save byte of every brew command, which is how profile
        selection works on WiFi machines.
        """
        if not 1 <= profile <= 5:
            raise DeLonghiApiError(f"Profile must be 1-5, got {profile}")
        # len = total(7) - 1 = 6: [0x0D][0x06][0xA9][0xF0 flags][profile] + CRC(2)
        body = bytes([0x0D, 0x06, 0xA9, 0xF0, profile])
        _LOGGER.info("Setting active profile to %d on %s", profile, dsn)
        return self.send_command(dsn, body + self._crc16(body))

    def sync_recipes(self, dsn: str, profile: int = 1) -> bool:
        """Backward-compatible alias for ``set_active_profile``.

        ECAM 0xA9 selects the active profile; the recipe upload to the cloud
        is a side effect performed by the machine.
        """
        return self.set_active_profile(dsn, profile)

    # ── Bean Adapt (issue #7) ─────────────────────────────────────────────
    # Opcodes shared by @MattG-K: 0xB9 select, 0xBA read, 0xBB write. Full
    # framing mirrors every other ECAM command already in use:
    #   [0x0D][len][opcode][payload][CRC-16/SPI-FUJITSU]
    # where ``len = total_size - 1``.

    @staticmethod
    def _build_bean_select_body(slot: int) -> bytes:
        """Build Select Bean System (0xB9) body — single slot byte payload."""
        if not 1 <= slot <= 7:
            raise DeLonghiApiError(f"Bean slot must be 1-7, got {slot}")
        # total = 1(header) + 1(len) + 1(opcode) + 1(slot) + 2(crc) = 6
        return bytes([0x0D, 0x05, OPCODE_SELECT_BEAN_SYSTEM, slot])

    @staticmethod
    def build_bean_select_f0(bean_index: int) -> bytes:
        """Experimental #109 capture: B9 F0 + sensor index, not legacy slot.

        Cloud history shows this shape but not successful machine application.
        Keep it separate from select_bean_system until hardware validation.
        """
        if type(bean_index) is not int or not 0 <= bean_index <= 6:
            raise DeLonghiApiError("Bean index must be a whole number from 0 to 6")
        body = bytes([0x0D, 0x06, OPCODE_SELECT_BEAN_SYSTEM, 0xF0, bean_index])
        return body + DeLonghiApi._crc16(body)

    @staticmethod
    def _build_bean_read_body(slot: int) -> bytes:
        """Build Read Bean System (0xBA) body — single slot byte payload."""
        if not 1 <= slot <= 7:
            raise DeLonghiApiError(f"Bean slot must be 1-7, got {slot}")
        # total = 6, len = 5 (same layout as select)
        return bytes([0x0D, 0x05, OPCODE_READ_BEAN_SYSTEM, slot])

    @staticmethod
    def _encode_bean_name(name: str) -> bytes:
        """Encode a bean profile name as 40 bytes UTF-16-BE, null padded.

        The Coffee Link app accepts up to 20 UTF-16 code units before
        running out of room in the fixed 40-byte name field. We raise on
        anything longer so the caller gets a clean error instead of a
        silently-truncated profile.
        """
        encoded = name.encode("utf-16-be")
        if len(encoded) > BEAN_NAME_MAX_BYTES:
            raise DeLonghiApiError(f"Bean name too long: {len(encoded)} bytes (max {BEAN_NAME_MAX_BYTES} UTF-16-BE)")
        return encoded.ljust(BEAN_NAME_MAX_BYTES, b"\x00")

    @classmethod
    def _build_bean_write_body(
        cls,
        slot: int,
        name: str,
        temperature: int,
        intensity: int,
        grinder: int,
        flag1: int = 0,
        flag2: int = 1,
    ) -> bytes:
        """Build Write Bean System (0xBB) body.

        Payload layout (46 bytes, matches MattG-K's capture in issue #7):

            [slot: 1B][name: 40B UTF-16-BE null padded][tail: 5B]

        Tail bytes ``[temperature, intensity, grinder, flag1, flag2]`` use
        the raw magic values the Coffee Link app sends on the wire — the
        semantic mapping (e.g. high=0x0A, strong=0x02, grinder level → 0x04
        for level 5) may differ per model and is what the HA user has to
        tell us on issue #7 for the next revision.
        """
        if not 1 <= slot <= 7:
            raise DeLonghiApiError(f"Bean slot must be 1-7, got {slot}")
        if not 0 <= temperature <= 0xFF:
            raise DeLonghiApiError(f"temperature must be 0-255, got {temperature}")
        if not 0 <= intensity <= 0xFF:
            raise DeLonghiApiError(f"intensity must be 0-255, got {intensity}")
        if not 0 <= grinder <= 0xFF:
            raise DeLonghiApiError(f"grinder must be 0-255, got {grinder}")
        if flag1 not in (0, 1):
            raise DeLonghiApiError(f"flag1 must be 0 or 1, got {flag1}")
        if flag2 not in (0, 1):
            raise DeLonghiApiError(f"flag2 must be 0 or 1, got {flag2}")

        name_bytes = cls._encode_bean_name(name)
        payload = bytes([slot]) + name_bytes + bytes([temperature, intensity, grinder, flag1, flag2])
        # total = 1(0x0D) + 1(len) + 1(opcode) + 46(payload) + 2(crc) = 51
        return bytes([0x0D, len(payload) + 4, OPCODE_WRITE_BEAN_SYSTEM]) + payload

    def select_bean_system(self, dsn: str, slot: int) -> bool:  # send_command retries (F-API-02)
        """Activate a bean profile on the machine (ECAM 0xB9)."""
        body = self._build_bean_select_body(slot)
        cmd = body + self._crc16(body)
        _LOGGER.info("Selecting bean system slot %d on %s", slot, dsn)
        return self.send_command(dsn, cmd)

    def read_bean_system(self, dsn: str, slot: int) -> bool:  # send_command retries (F-API-02)
        """Ask the machine to publish a bean profile (ECAM 0xBA).

        The machine answers through the normal property push channel
        (``d250-d256_beansystem_N``), so the caller typically follows up
        with ``get_bean_systems`` on the next refresh cycle.
        """
        body = self._build_bean_read_body(slot)
        cmd = body + self._crc16(body)
        _LOGGER.info("Reading bean system slot %d on %s", slot, dsn)
        return self.send_command(dsn, cmd)

    def write_bean_system(  # send_command retries (F-API-02)
        self,
        dsn: str,
        slot: int,
        name: str,
        temperature: int,
        intensity: int,
        grinder: int,
        flag1: int = 0,
        flag2: int = 1,
    ) -> bool:
        """Write a Bean Adapt profile (ECAM 0xBB)."""
        body = self._build_bean_write_body(slot, name, temperature, intensity, grinder, flag1, flag2)
        cmd = body + self._crc16(body)
        _LOGGER.info(
            "Writing bean system slot %d name=%r temperature=%d intensity=%d grinder=%d on %s: %s",
            slot,
            name,
            temperature,
            intensity,
            grinder,
            dsn,
            cmd.hex(),
        )
        return self.send_command(dsn, cmd)

    def _pre_brew_check(self, dsn: str, recipe: bytes, beverage_key: str, status: dict[str, Any] | None = None) -> None:
        """Check machine state before brewing. Raises DeLonghiApiError on problems.

        ``status`` may carry a pre-fetched (and LAN-corrected) status dict so
        the check does not run against a stale cloud monitor — on
        DL-millcore/PD Soul the cloud only refreshes while the Coffee Link
        app is open, so a cloud-only read here refuses valid brews (issue #50).
        """
        _LOGGER.debug("_pre_brew_check: checking machine state for %s", beverage_key)
        try:
            if status is None:
                status = self.get_status(dsn)
        except (DeLonghiApiError, DeLonghiAuthError) as err:
            _LOGGER.warning(
                "Pre-brew safety check skipped for %s: status fetch failed (%s). "
                "Sending the command anyway — the firmware is the last-resort guard.",
                beverage_key,
                err,
            )
            return

        # Check machine state
        machine_state = status.get("machine_state", "Unknown")
        if machine_state == "Unknown":
            # get_status() swallows its own transport/parse errors and
            # returns this sentinel instead of raising — the except branch
            # above never sees it. Same lenient behaviour (send anyway),
            # but the skip needs to be visible without enabling debug logs
            # (F-API-05) — this is exactly the "nothing happens" symptom
            # users report with no trace in their logs.
            _LOGGER.warning(
                "Pre-brew safety check skipped for %s: machine state unknown "
                "(cloud status unreadable). Sending the command anyway.",
                beverage_key,
            )
        if machine_state == "Off":
            raise DeLonghiApiError(f"Cannot brew {beverage_key}: machine is off. Power on first.")
        if machine_state == "Brewing":
            raise DeLonghiApiError(f"Cannot brew {beverage_key}: machine is already brewing.")
        # "Error" included (issue #145): a faulted machine must not take a
        # brew either, and on DL-millcore the descale program itself reads
        # as state 4 — this closes the gap even for frames the parser
        # cannot positively identify as a descale.
        if machine_state in ("Descaling", "Rinsing", "Going to sleep", "Turning On", "Heating", "Error"):
            raise DeLonghiApiError(f"Cannot brew {beverage_key}: machine is busy ({machine_state}).")

        # Check blocking alarms
        alarms = status.get("alarms", [])
        alarm_names = [a["name"] for a in alarms]

        blocking = {
            "Water Tank Empty",
            "Grounds Container Full",
            "Coffee Beans Empty",
            "Coffee Beans Empty 2",
            "Drip Tray Missing",
            "Water Tank Missing",
            "Grid Missing",
            "Hydraulic Problem",
            "Heater Probe Failure",
            "Infuser Motor Failure",
            "Steamer Probe Failure",
            "Bean Hopper Absent",
        }
        active_blocking = [a for a in alarm_names if a in blocking]
        if active_blocking:
            raise DeLonghiApiError(f"Cannot brew {beverage_key}: {', '.join(active_blocking)}")

        # Check accessory requirement using monitor data already in status
        required_acc = self._get_recipe_accessory(recipe)
        if required_acc and required_acc > 1:
            monitor_raw = status.get("monitor_raw")
            if monitor_raw:
                try:
                    raw = bytes.fromhex(monitor_raw)
                    # Issue #146: the accessory sits at byte [4] on 0x75
                    # (Striker/Eletta) frames — byte [5] there is switch
                    # bits, 0 with either carafe attached, which refused
                    # every milk drink. Other families keep byte [5].
                    is_0x75 = len(raw) > 2 and raw[2] == 0x75
                    acc_index = 4 if is_0x75 else 5
                    current_acc = raw[acc_index] if len(raw) > acc_index else 0
                    if is_0x75 and current_acc == 4:
                        raise DeLonghiApiError(
                            f"Cannot brew {beverage_key}: milk carafe in clean position "
                            "(turn the carafe dial back to a milk position)"
                        )
                    if current_acc < 2:
                        acc_names = {0: "nothing", 1: "hot water spout"}
                        raise DeLonghiApiError(
                            f"Cannot brew {beverage_key}: milk module required "
                            f"(current: {acc_names.get(current_acc, current_acc)})"
                        )
                except (ValueError, IndexError):
                    pass

        _LOGGER.debug(
            "_pre_brew_check: OK — state=%s, alarms=%s, accessory_required=%s",
            machine_state,
            alarm_names or "none",
            required_acc,
        )

    @staticmethod
    def _get_recipe_accessory(recipe: bytes) -> int | None:
        """Extract ACCESSORIO(28) param from recipe if present."""
        raw = recipe[6:-2]
        big = DeLonghiApi._BIG_PARAMS
        i = 0
        while i < len(raw):
            pid = raw[i]
            if pid == 28 and i + 1 < len(raw):  # ACCESSORIO
                return raw[i + 1]
            if pid in big and i + 2 < len(raw):
                i += 3
            elif i + 1 < len(raw):
                i += 2
            else:
                break
        return None

    @staticmethod
    def _crc16(data: bytes) -> bytes:
        """CRC-16/SPI-FUJITSU checksum."""
        crc = 0x1D0F
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                if crc & 0x8000:
                    crc = (crc << 1) ^ 0x1021
                else:
                    crc = crc << 1
        crc &= 0xFFFF
        return crc.to_bytes(2, byteorder="big")

    # 16-bit parameter IDs (quantities in mL)
    _BIG_PARAMS: set[int] = {1, 9, 15}  # COFFEE, MILK, HOT_WATER

    # Fixed overhead of a finished brew frame: 6 header bytes
    # (0x0D, len, 0x83, 0xF0, bev_id, 0x03) + profile_save + CRC(2). Anything
    # shorter cannot carry a profile byte.
    _BREW_FRAME_MIN_LEN: int = 9

    @classmethod
    def _assert_frame_profile(cls, frame: bytes, profile: int) -> None:
        """Refuse a ready-made brew frame that would not select ``profile``.

        The ``profile_save`` byte — the last one before the CRC, written as
        ``(profile << 2) | 2`` — is what makes the machine switch user
        profiles. Some models store the finished 0x83 command in the cloud
        instead of a 0xD0 recipe, so the builder hands it straight through;
        that frame must be checked before it reaches the transport, otherwise
        asking for profile 3 while only a profile-1 frame exists brews from a
        slot the UI does not show (issue #79 review, acceptance case 4).

        Patching the byte instead is not an option: the frame carries a CRC
        computed over it, and its quantities belong to the profile it was
        captured for. Rejecting is the only honest answer.

        Raises:
            DeLonghiApiError: the frame encodes another profile, or is too
                short to carry a profile byte at all (so it cannot be proven
                to select the requested one).
        """
        if len(frame) < cls._BREW_FRAME_MIN_LEN:
            raise DeLonghiApiError(
                f"Prebuilt brew frame is too short ({len(frame)} bytes) to carry a profile "
                f"byte; cannot verify it selects profile {profile}"
            )
        encoded = frame[-3] >> 2
        if encoded != profile:
            raise DeLonghiApiError(
                f"Prebuilt brew frame encodes profile {encoded} (profile_save 0x{frame[-3]:02X}), "
                f"but profile {profile} was requested; refusing to brew a profile the user "
                "did not select"
            )

    @classmethod
    def _recipe_to_brew_command(
        cls,
        recipe: bytes,
        is_iced: bool = False,
        is_cold_brew: bool = False,
        intensity: int = 1,
        profile: int = 2,
        action_byte: int = 0x03,
    ) -> bytes:
        """Convert stored recipe (0xD0/0xA6) to brew command (0x0D/0x83).

        Recipe params are [id][value] pairs (2 bytes) or [id][hi][lo] (3 bytes
        for 16-bit params: COFFEE=1, MILK=9, HOT_WATER=15).

        Rules verified against 9 MITM captures (espresso, hot_water, tea,
        iced_americano, iced_cappuccino, cold_brew_original, cold_brew_intense,
        cold_brew_to_mix, americano_froid):
        - Exclude VISIBLE(25) — recipe-only
        - For iced/cold_brew: also exclude COFFEE(1), MILK(9), HOT_WATER(15)
        - For iced: append ICED(31)=0
        - For cold_brew: append ICED(31)=3 + INTENSITY(38)=value
        - Always append RINSE(39)=1

        Action byte: 0x03 is what the 9 captures used. Issue #130 reports an
        ECAM452.67.G (Striker_cb 1.1.0) accepting Cold Brew (drink id 120)
        with action byte 0x01 as well — a permissive firmware, not a
        different requirement; keep 0x03 as the default.
        - End with profile_save = (profile << 2) | 2

        A frame that already starts with 0x0D is already a brew command and is
        returned untouched — but only after :meth:`_assert_frame_profile`
        proved it encodes the requested profile.

        Raises:
            DeLonghiApiError: ``profile`` is not a supported slot (a whole
                number 1-5, same boundary as ``brew_custom`` /
                ``set_active_profile``), or a prebuilt frame selects another
                profile.
        """
        # bool is an int subclass: True would sneak through as slot 1.
        if isinstance(profile, bool) or not isinstance(profile, int) or not 1 <= profile <= 5:
            raise DeLonghiApiError(f"Profile must be 1-5, got {profile}")

        if recipe[0] == 0x0D:
            cls._assert_frame_profile(recipe, profile)
            return recipe

        bev_id = recipe[5]
        raw = recipe[6:-2]

        exclude: set[int] = {25, 27}  # VISIBLE + IDX_LEN always excluded
        if is_iced or is_cold_brew:
            exclude.update({1, 9, 15})  # Exclude quantities

        brew_params = bytearray()
        i = 0
        while i < len(raw):
            pid = raw[i]
            if pid in cls._BIG_PARAMS and i + 2 < len(raw):
                if pid not in exclude:
                    brew_params += raw[i : i + 3]
                i += 3
            elif i + 1 < len(raw):
                if pid not in exclude:
                    brew_params += raw[i : i + 2]
                i += 2
            else:
                break

        brew_params += bytearray([27, 1])  # IDX_LEN=1 (always, matches app behavior)

        if is_iced:
            brew_params += bytearray([31, 0])
        elif is_cold_brew:
            brew_params += bytearray([31, 3, 38, intensity])

        brew_params += bytearray([39, 1])  # RINSE=1

        total = 6 + len(brew_params) + 1 + 2
        body = (
            bytes([0x0D, total - 1, 0x83, 0xF0, bev_id, action_byte]) + bytes(brew_params) + bytes([(profile << 2) | 2])
        )
        return body + cls._crc16(body)

    def get_profiles(self, dsn: str) -> dict[str, Any]:
        """Get profiles (fetches properties)."""  # noqa: D401
        return self.parse_profiles(self.get_properties(dsn))

    def parse_profiles(self, props: dict[str, Any]) -> dict[str, Any]:
        """Parse user profiles from pre-fetched properties."""
        profiles: dict[int, dict[str, Any]] = {}
        # Issue #78: do NOT invent slot 1 when the machine never publishes d286.
        # ``active`` stays None until a real, in-range (1-5) value is observed.
        active: int | None = None

        colors = {0: "green", 1: "red", 2: "blue", 3: "orange"}
        figures = {0: "woman", 1: "man", 2: "kid"}

        # d051_profile_name1_3: profiles 1-3
        if "d051_profile_name1_3" in props:
            val = props["d051_profile_name1_3"].get("value")
            if val:
                try:
                    raw = base64.b64decode(val)
                    _LOGGER.debug("Profile raw d051: %s (%d bytes)", raw.hex(), len(raw))
                    data = raw[6:-2]
                    _LOGGER.debug("Profile data (after header): %s (%d bytes)", data.hex(), len(data))
                    # Each profile: 20 bytes name (UTF-16-BE) + 2 bytes metadata
                    stride = 22
                    for i in range(3):
                        offset = i * stride
                        if offset + 20 <= len(data):
                            name = _decode_utf16(data[offset : offset + 20])
                            icon = data[offset + 20] if offset + 20 < len(data) else 0
                            if icon == 0xFF:
                                # Issue #146: deleted slot — the name lingers
                                # in d051 but the icon byte is 0xFF; do not
                                # offer the profile in the select.
                                continue
                            profiles[i + 1] = {
                                "name": name,
                                "color": colors.get(icon // 3, "unknown"),
                                "figure": figures.get(icon % 3, "unknown"),
                                "icon_id": icon,
                            }
                except (ValueError, UnicodeDecodeError):
                    pass

        # d052_profile_name4: profile 4
        if "d052_profile_name4" in props:
            val = props["d052_profile_name4"].get("value")
            if val:
                try:
                    raw = base64.b64decode(val)
                    data = raw[6:-2]
                    if len(data) >= 20:
                        name = _decode_utf16(data[:20])
                        icon = data[20] if len(data) > 20 else 0
                        if icon == 0xFF:
                            # Deleted slot, same 0xFF marker as d051 (#146).
                            profiles.pop(4, None)
                        else:
                            profiles[4] = {
                                "name": name,
                                "color": colors.get(icon // 3, "unknown"),
                                "figure": figures.get(icon % 3, "unknown"),
                                "icon_id": icon,
                            }
                except (ValueError, UnicodeDecodeError):
                    pass

        # Active profile from d286_mach_sett_profile
        if "d286_mach_sett_profile" in props:
            val = props["d286_mach_sett_profile"].get("value")
            if val:
                with contextlib.suppress(ValueError, IndexError):
                    active = self._active_profile_from_d286(base64.b64decode(val))

        return {"active": active, "profiles": profiles}

    def get_bean_systems(self, dsn: str) -> list[dict[str, Any]]:
        """Get beans (fetches properties)."""  # noqa: D401
        return self.parse_bean_systems(self.get_properties(dsn))

    def parse_bean_systems(self, props: dict[str, Any]) -> list[dict[str, Any]]:
        """Parse bean systems from pre-fetched properties.

        Each ``d250-d256_beansystem_N`` property wraps an ECAM bean profile.
        After the 5-byte ECAM header and before the trailing 2-byte CRC, the
        payload contains two 20-byte UTF-16-BE strings (local + English name)
        followed by a handful of Bean Adapt parameter bytes. We surface those
        trailing bytes as ``raw_params_hex`` so users with a configured bean
        profile can share the exact layout for issue #7 without us inventing
        a decoder.
        """
        beans: list[dict[str, Any]] = []

        for i in range(7):
            prop_name = f"d{250 + i}_beansystem_{i}"
            if prop_name not in props:
                continue
            val = props[prop_name].get("value")
            if not val:
                continue
            try:
                raw = base64.b64decode(val)
                data = raw[5:-2]
                # H-logic-1 (2026-05-08): decode each 20-byte name slot
                # explicitly. ``_decode_utf16`` was hardened in beta.14 to
                # truncate at the first 2-byte NUL pair (good — protects
                # adjacent struct fields from leaking into the name), so
                # decoding the whole ``data`` blob and then split-on-NUL
                # never yielded the second slot. Slice deliberately.
                if len(data) >= 20:
                    local_name = _decode_utf16(data[:20])
                elif data:
                    # Truncated firmware payload (real machines pad to 40+
                    # bytes; this branch keeps the parser tolerant for the
                    # test fixtures that ship a single short name).
                    local_name = _decode_utf16(data)
                else:
                    local_name = f"Bean {i}"
                english_name = _decode_utf16(data[20:40]) if len(data) >= 40 else local_name
                if not local_name:
                    local_name = f"Bean {i}"
                if not english_name:
                    english_name = local_name
                # The first 40 bytes of ``data`` are the two UTF-16-BE names
                # (20 bytes each). Everything after that belongs to the Bean
                # Adapt parameter block — temperature, intensity, grinder,
                # etc. — but the exact layout differs per model and the
                # write format MattG-K captured in issue #7 cannot be
                # assumed to match 1:1. Expose it verbatim for now.
                raw_params_hex = data[40:].hex() if len(data) > 40 else ""
                beans.append(
                    {
                        "id": i,
                        "name": local_name,
                        "english_name": english_name,
                        "raw_bytes": len(raw),
                        "raw_params_hex": raw_params_hex,
                    }
                )
            except (ValueError, UnicodeDecodeError):
                beans.append(
                    {
                        "id": i,
                        "name": f"Bean {i}",
                        "english_name": f"Bean {i}",
                        "raw_bytes": 0,
                        "raw_params_hex": "",
                    }
                )

        return beans

    def parse_bean_system_par(self, props: dict[str, Any]) -> dict[str, Any]:
        """Return raw Bean Adapt parameter block (``d260_beansystem_par``).

        This property is documented in MattG-K's issue #7 capture as the
        global parameter table that the machine uses for grinder/flow/temp
        calibration. We expose the raw bytes verbatim until a diff across
        before/after Bean Adapt runs gives us a confirmed field layout.
        """
        prop = props.get("d260_beansystem_par")
        if not isinstance(prop, dict):
            return {}
        val = prop.get("value")
        if not val:
            return {}
        try:
            raw = base64.b64decode(val)
        except (ValueError, TypeError, base64.binascii.Error):
            return {"raw_hex": "", "raw_bytes": 0, "error": "decode_failed"}
        return {"raw_hex": raw.hex(), "raw_bytes": len(raw)}

    def get_available_beverages(self, dsn: str) -> list[str]:
        """Get beverages (fetches properties)."""  # noqa: D401
        return self.parse_available_beverages(self.get_properties(dsn))

    def parse_available_beverages(self, props: dict[str, Any]) -> list[str]:
        """Parse available beverages from pre-fetched properties.

        Tries profile 2 first (user defaults), falls back to profile 1,
        then any _rec_N_ pattern. Some models only have profile 1.
        """
        # Log all recipe/custom properties for debugging
        rec_props = sorted(n for n in props if "_rec_" in n or "custom" in n.lower())
        if rec_props:
            _LOGGER.debug("Recipe properties (%d): %s", len(rec_props), ", ".join(rec_props))

        # Parse custom recipe names (d053_custom_name_13, d054_custom_name_46)
        custom_names: dict[int, str] = {}
        for cprop, start_idx in (("d053_custom_name_13", 1), ("d054_custom_name_46", 4)):
            if cprop in props:
                val = props[cprop].get("value")
                if val:
                    try:
                        raw = base64.b64decode(val)
                        data = raw[6:-2] if len(raw) > 8 else raw
                        for i in range(3):
                            offset = i * 22
                            if offset + 20 <= len(data):
                                name = _decode_utf16(data[offset : offset + 20])
                                if name:
                                    slot = start_idx + i
                                    custom_names[slot] = name
                                    _LOGGER.debug("Custom recipe %d: '%s'", slot, name)
                    except (ValueError, UnicodeDecodeError):
                        pass

        beverages: set[str] = set()

        # Add custom recipes (d240-d245 for Eletta, d028-d033 for PrimaDonna Soul)
        for slot in range(1, 7):
            for prop_name in (f"d{239 + slot}_rec_custom_{slot}", f"d{27 + slot:03d}_rec_custom_{slot}"):
                if prop_name in props:
                    val = props[prop_name].get("value")
                    if val and isinstance(val, str) and not val.startswith("{"):
                        bev_key = f"custom_{slot}"
                        beverages.add(bev_key)
                        _LOGGER.debug("Custom beverage discovered: %s (from %s)", bev_key, prop_name)
                        break

        # Extract beverage keys from recipe properties.
        # Two naming conventions exist:
        #   Eletta Explore:    d302_rec_{profile}_{key}  → split gives [prefix, "{profile}_{key}"]
        #   PrimaDonna Soul:   d{num}_{profile}_rec_{key} → split gives ["{num}_{profile}", "{key}"]
        #   PrimaDonna (default): d{num}_rec_{key}        → split gives ["{num}", "{key}"]
        for name in props:
            if "_rec_" not in name or "custom" in name or "priority" in name or "recipe_custom_name" in name:
                continue
            parts = name.split("_rec_", 1)
            if len(parts) != 2 or not parts[0].startswith("d"):
                continue
            rest = parts[1]  # e.g. "2_espresso" or "espresso" or "custom_1"

            # Eletta format: rest = "{profile}_{key}" where profile is a single digit
            if len(rest) > 2 and rest[0].isdigit() and rest[1] == "_":
                bev = rest[2:]
            else:
                # PrimaDonna format: rest is just the key (profile is before _rec_)
                bev = rest

            if bev and not bev.isdigit() and not bev.startswith("custom_") and bev not in TEMPLATE_BEVERAGE_KEYS:
                beverages.add(bev)

        _LOGGER.debug("parse_available_beverages: found %d beverages: %s", len(beverages), sorted(beverages))

        # Store custom names for button labels
        self._custom_recipe_names = custom_names

        return sorted(beverages)

    def get_custom_recipe_names(self) -> dict[str, str]:
        """Return custom recipe names keyed by beverage key."""
        return {f"custom_{slot}": name for slot, name in getattr(self, "_custom_recipe_names", {}).items()}
