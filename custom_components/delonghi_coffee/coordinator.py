"""Data update coordinator for De'Longhi Coffee."""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import requests
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import DeLonghiApi, DeLonghiApiError, DeLonghiAuthError, DeLonghiUnsupportedError
from .const import (
    ACTIVE_MACHINE_STATES,
    ACTIVE_SCAN_INTERVAL_SECONDS,
    BREW_ACK_POLL,
    BREW_ACK_TIMEOUT,
    CONF_SELECTED_PROFILE,
    CONTENTSTACK_RETRY_MAX,
    DOMAIN,
    FULL_REFRESH_INTERVAL,
    LAN_BREW_QUEUE_TTL_SECONDS,
    LAN_KEEPALIVE_SECONDS,
    LAN_MONITOR_MAX_AGE_SECONDS,
    LAN_MONITOR_RECOVERY_DEFER_SECONDS,
    LAN_MONITOR_REREGISTER_BACKOFF_INITIAL_SECONDS,
    LAN_MONITOR_REREGISTER_BACKOFF_MAX_SECONDS,
    LAN_PENDING_RECOVERY_BLOCK_SECONDS,
    LAN_SESSION_STALE_SECONDS,
    MONITOR_STALE_TIMEOUT,
    MQTT_KEEPALIVE_INTERVAL,
    SCAN_INTERVAL_SECONDS,
)
from .contentstack import fetch_bean_adapt, fetch_coffee_beans, fetch_drink_catalog
from .lan import _LAN_LOGGER, DeLonghiLanServer, LanError, LanServerConfig, register_with_device
from .local_baseline import LocalBaselineStore
from .logger import get_diagnostic_dump, get_logger, sanitize

_LOGGER = get_logger(__name__)

# Property names that carry the MonitorDataV2 datapoint. The cloud exposes
# ``d302_monitor_machine`` (Eletta) or ``d302_monitor`` (PrimaDonna Soul),
# and the machine pushes the same names on the LAN socket.
LAN_MONITOR_PROPERTIES: tuple[str, ...] = ("d302_monitor_machine", "d302_monitor")

# Issue #115: command properties are outbound-only. DL-millcore firmware
# echoes the last accepted command back as an incoming datapoint
# (``echo=true``) for hours — up to 24 h in field logs, over a thousand
# echoes of one brew command. Nothing consumes a cached command, so
# caching it only exposes a stale command as if it were state and logs
# every echo at INFO. Inbound command echoes are dropped, never cached
# and never re-queued.
LAN_COMMAND_PROPERTIES: frozenset[str] = frozenset({"data_request", "app_data_request"})

# Issue #115 follow-up: monitor states that mean a beverage cycle is
# physically running. Extraction can also move the progress bytes while
# the state byte still reads Ready (issue #83), so the brew-start check
# treats Ready + progress > 0 as brewing evidence too.
BREW_ACTIVE_STATES: frozenset[str] = frozenset(
    {
        "Brewing",
        "Preparing Milk",
        "Preparing Milk Alt",
        "Preparing Chocolate",
        "Dispensing Hot Water",
        "Cleaning Milk System",
    }
)

# Issue #114: the bean-slot properties api.parse_bean_systems reads
# (``d250_beansystem_0`` … ``d256_beansystem_6``). A LAN push of one of these
# is the machine's freshest word about that slot, so it can refresh the Bean
# System sensor immediately instead of waiting for the cloud full refresh.
BEAN_SYSTEM_PROPERTIES: tuple[str, ...] = tuple(f"d{250 + i}_beansystem_{i}" for i in range(7))

# Issue #46: one transient cloud hiccup (requests ConnectionError seen
# ~1.1x/day in user logs) used to mark every entity unavailable for a full
# poll cycle. Before giving up, retry the failed fetch once after a short
# pause — long enough to ride out a Wi-Fi/AP blip, short enough to stay well
# inside the 60s poll budget. This applies to the full-refresh
# ``get_properties`` fetch — the only cloud call in the poll cycle that can
# still raise (``api.get_status`` swallows transport errors internally and
# returns ``status=UNKNOWN``, so wrapping it would be dead code).
TRANSIENT_RETRY_DELAY_SECONDS: float = 2.0

# Keys a parsed monitor frame may override in the status / data dicts.
_LAN_MONITOR_STATUS_KEYS: tuple[str, ...] = (
    "machine_state",
    "action",
    "progress",
    "alarms",
    "alarm_word",
    "profile",
    # Issue #146: attached accessory decoded from 0x75 frames.
    "accessory",
    "monitor_raw",
    # Issue #47: a frame the machine pushed itself carries its own clock, and
    # it must win over whatever the cloud cache says — the LAN is the fresher
    # witness of the two.
    "monitor_ts",
)


def _valid_slot(value: Any) -> bool:
    """True when ``value`` is a usable profile slot: a whole number in 1..5.

    Issue #78 review (PR #79): the old ``> 0`` test was too loose — it accepted
    ids the machine never offers (7) and let a half-parsed value pass for a
    choice. Anything else (``None``, 0, 7, ``"3"``) means *no slot*, so the
    resolver stays unresolved and the caller must ask instead of brewing on an
    invented slot 1.
    """
    return isinstance(value, int) and 1 <= value <= 5


def _auto_target_from(cloud: Any, monitor: Any) -> int | None:
    """Derive the automatic profile target from a cloud + monitor reading.

    Pure (no state). The single rule shared by the per-poll observation and the
    LAN push, so ``resolve_profile()`` and the published observation can never
    disagree (numanx11 #79 round 3):
      - both valid and different -> ``None`` (conflict: ask, never guess)
      - cloud valid (no conflict) -> cloud (authoritative touchscreen signal)
      - only monitor valid -> monitor
      - neither -> ``None``
    """
    cloud_ok = _valid_slot(cloud)
    mon_ok = _valid_slot(monitor)
    if cloud_ok and mon_ok and cloud != monitor:
        return None
    if cloud_ok:
        return cloud
    if mon_ok:
        return monitor
    return None


class BrewReceipt(asyncio.Event):
    """Capture the observation baseline at the exact LAN command poll."""

    def __init__(self, shape: bool, snapshot: Callable[[BrewReceipt], None], valid: Callable[[], bool] | None = None):
        super().__init__()
        self.shape = shape
        self._snapshot = snapshot
        self._valid = valid
        self.queued_at = monotonic()
        self._expiry_logged = False
        self.polled_at = 0.0
        self.session: Any = None
        self.epoch: int | None = None
        self.monitor_raw: str | None = None
        self.response: Any = None
        self.last_ready_at = 0.0
        self.accepted = False
        self.ambiguous = False
        self.retry_queued = False

    def should_deliver(self) -> bool:
        # Issue #148: a queued brew must never be delivered stale. While
        # the module stalls the LAN queue is not drained, so without this
        # bound a beverage requested hours earlier would start as soon as
        # polling resumes. Expiry wins over the retry guard: an expired
        # command is dropped here, never sent.
        age = monotonic() - self.queued_at
        if age > LAN_BREW_QUEUE_TTL_SECONDS:
            if not self._expiry_logged:
                self._expiry_logged = True
                _LOGGER.warning(
                    "Dropping queued LAN brew command: waited %.0fs for pickup, over the %.0fs limit (issue #148)",
                    age,
                    LAN_BREW_QUEUE_TTL_SECONDS,
                )
            return False
        try:
            return self._valid is None or self._valid()
        except Exception:  # noqa: BLE001
            return False

    def set(self) -> None:
        if not self.is_set():
            try:
                self._snapshot(self)
            except Exception:  # noqa: BLE001
                self.ambiguous = True
        super().set()


class QueuedCommandReceipt(asyncio.Event):
    """Fetch marker carrying the #148 queue TTL for non-brew LAN commands.

    The LAN poll handler consults ``should_deliver`` generically: a queued
    command whose marker reports False is dropped and a heartbeat is
    served instead. ``BrewReceipt`` carries that guard for brews, but its
    snapshot is wired to the brew acknowledgement — a plain command
    (cancel, issue #159) needs the same age bound without the brew
    baggage, so it never starts an operation long after it was requested.
    """

    def __init__(self) -> None:
        super().__init__()
        self.queued_at = monotonic()
        self._expiry_logged = False

    def should_deliver(self) -> bool:
        age = monotonic() - self.queued_at
        if age > LAN_BREW_QUEUE_TTL_SECONDS:
            if not self._expiry_logged:
                self._expiry_logged = True
                _LOGGER.warning(
                    "Dropping queued LAN command: waited %.0fs for pickup, over the %.0fs limit (issue #148)",
                    age,
                    LAN_BREW_QUEUE_TTL_SECONDS,
                )
            return False
        return True


class DeLonghiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator to fetch data from De'Longhi machine.

    Light poll every 60s: only status/monitor (1-2 API calls)
    Full refresh every 10min: ping + single properties fetch (2 API calls)

    Before optimization: ~186-267 API calls/hour
    After: ~70 API calls/hour (3x reduction)
    """

    def __init__(
        self, hass: HomeAssistant, api: DeLonghiApi, dsn: str, config_entry: ConfigEntry | None = None
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            # Explicit config_entry: without it the base class falls back to
            # the `current_entry` ContextVar, an implicit dependency HA
            # discourages for custom components — and the ConfigEntryAuthFailed
            # reauth escalation depends on `self.config_entry` being set
            # (audit 2026-11-05).
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.api = api
        self.dsn = dsn
        self.beverages: list[str] = []
        self._last_full_refresh: float = 0
        self._last_keepalive: float = 0
        self._keepalive_failures: int = 0
        self._cached_counters: dict[str, Any] = {}
        # Issue #135: per-counter ``data_updated_at``, cached alongside the
        # counters so a 60 s poll still reports the age of the snapshot it is
        # serving instead of dropping the attribute until the next full refresh.
        self._cached_counters_updated_at: dict[str, str] = {}
        # Consecutive full refreshes during which the cloud stayed under a
        # local baseline, per counter key (issue #90). Keys that catch up, or
        # whose baseline was removed, simply disappear from this dict.
        self._baseline_mask_streak: dict[str, int] = {}
        self._baseline_revisions: dict[str, int] = {}
        self._cached_profiles: dict[str, Any] = {}
        self._cached_beans: list[dict[str, Any]] = []
        self._cached_bean_system_par: dict[str, Any] = {}
        self._lan_config: dict[str, Any] | None = None
        # Issue #50 stickiness — the last LAN monitor overlay, when it was
        # applied, and the cloud monitor raw it was applied over. While the
        # cloud raw stays unchanged (frozen cache) the overlay is kept even
        # if the LAN session goes stale, so a push gap cannot flicker
        # machine_state back to the frozen cloud value.
        self._lan_sticky: dict[str, Any] | None = None
        self._lan_sticky_at: float = 0.0  # monotonic() of the last LAN application
        self._lan_sticky_cloud_raw: str | None = None  # None = cloud raw not observed yet
        # monotonic() of the last monitor frame actually pushed by the
        # machine (issue #148). A handshake must never refresh this: only
        # a decrypted monitor datapoint proves the cached frame is fresh.
        self._lan_monitor_received_at: float | None = None
        self._last_cloud_monitor_raw: str | None = None  # raw from get_status, pre-overlay
        # Issue #148 follow-up — controlled re-registration when polling is
        # healthy but monitor pushes have stopped (see const.py). The
        # no-monitor clock covers a session that never pushed a frame since
        # startup; backoff resets on the next real monitor push.
        self._lan_no_monitor_since: float | None = None
        # Issue #115 follow-up — warn once per queued command when brewing
        # starts before the machine has fetched that command.
        self._brew_pending_warned: bool = False
        self._lan_reregister_next_at: float = 0.0
        self._lan_reregister_backoff: float = LAN_MONITOR_REREGISTER_BACKOFF_INITIAL_SECONDS
        # Issue #148: a due recovery is deferred once per episode when
        # the device was active on the data plane moments before (see
        # LAN_MONITOR_RECOVERY_DEFER_SECONDS); re-armed by a real
        # monitor push, like the backoff above.
        self._lan_recovery_deferred: bool = False
        # Issue #46 — pause before the single retry of a failed cloud fetch.
        # Instance attribute (not just the module constant) so tests can
        # collapse the wait to 0 without patching asyncio.sleep.
        self._transient_retry_delay: float = TRANSIENT_RETRY_DELAY_SECONDS
        # Issue #84 — background verify-and-retry task for the last brew send.
        # A new brew cancels a pending one so two verifiers never race.
        # The two waits are instance attributes (like _transient_retry_delay)
        # so tests can collapse them without patching asyncio.sleep.
        self._brew_ack_task: asyncio.Task | None = None
        self._brew_ack_timeout: float = BREW_ACK_TIMEOUT
        self._brew_ack_poll: float = BREW_ACK_POLL
        self._shape_ack_timeout: float = 45.0
        self._shape_ack_poll: float = 1.0
        self._active_shape_receipt: BrewReceipt | None = None
        stored_shapes = config_entry.data.get("lan_brew_shapes", {}) if config_entry else {}
        stored_shape = stored_shapes.get(dsn) if isinstance(stored_shapes, dict) else None
        self._lan_brew_shape = stored_shape if isinstance(stored_shape, bool) else False
        # Issue #78 / PR #79 review — two separate things, never conflated:
        #
        # ``selected_profile`` is the user's EXPLICIT choice only: restored from
        # the config entry, set by ``mark_profile_selection``, and changed only
        # when the user changes or clears it. Observation never writes it.
        #
        # ``_auto_profile`` is the AUTOMATIC default derived from what the
        # machine reports (fresh cloud ``active_profile`` / monitor byte). It is
        # computed only while there is no explicit choice, is never persisted and
        # is never promoted to ``selected_profile``.
        _saved = config_entry.data.get(CONF_SELECTED_PROFILE) if config_entry else None
        self.selected_profile: int | None = _saved if _valid_slot(_saved) else None
        self._auto_profile: int | None = None
        # last observed fresh cloud profile id; only a change observed in
        # session follows, and only in automatic mode (issue #78)
        self._last_d286: int | None = None
        self.seen_alarm_bits: set[int] = set()  # Track which inverted bits the machine supports
        self.custom_recipe_names: dict[str, str] = {}  # custom_1 → "café midi"
        self.drink_catalog: dict[int, dict] = {}  # ContentStack drink_id → {name, clusters, ingredients}
        self.bean_adapt: dict[str, Any] | None = None  # ContentStack bean adapt calibration
        self.coffee_beans: list[dict[str, Any]] = []  # ContentStack coffee bean catalog
        self._contentstack_loaded: bool = False
        # Backoff state for the one-shot ContentStack load: consecutive fetch
        # failures push the next attempt further out (see _load_contentstack)
        # so an unreachable CMS cannot spam the HA error log every 10 minutes.
        self._cs_failures: int = 0
        self._cs_next_retry: float = 0.0  # monotonic(); 0.0 = attempt allowed
        self._model_identified: bool = False
        self._last_monitor_raw: str | None = None
        self._monitor_stale_count: int = 0
        self._monitor_last_changed: float = monotonic()
        self._monitor_stale_timeout: int = MONITOR_STALE_TIMEOUT
        self.diagnostic_mode: bool = False
        self._last_diagnostic: dict[str, Any] = {}
        self._last_all_props: dict[str, Any] = {}
        # LAN server (Phase 1 — observe mode)
        self._lan_server: DeLonghiLanServer | None = None
        self._lan_active: bool = False
        self._lan_start_attempted: bool = False
        # LAN session state machine (issue #50): periodic keep-alive/re-open
        # job, when the last POST was accepted, and a one-shot warning flag.
        self._lan_session_unsub: Callable[[], None] | None = None
        self._lan_open_pending_since: float = 0.0
        self._lan_no_handshake_warned: bool = False
        self._lan_properties: dict[str, Any] = {}
        self.last_lan_monitor_utc: str | None = None
        # Fast-poll window: when a brew button is pressed the cloud Ayla
        # 60s polling rate misses the transient Brewing / Pre-brewing /
        # Frothing milk / Rinsing / Steaming states (each lasts ~10-30s).
        # Callers may invoke request_fast_poll() to shorten the interval
        # for a bounded window (default 60s window @ 5s interval) so
        # automations that watch machine_state actually see the brew flow.
        self._fast_poll_until: float | None = None
        # Active-state polling: when the machine reports a transient state
        # (Brewing, Turning On, …) we automatically shorten the interval to
        # ACTIVE_SCAN_INTERVAL_SECONDS so state transitions surface in
        # near-real-time without the user pressing anything. Reverts to the
        # normal 60s once the machine settles.
        self._active_polling: bool = False
        # Cache the canonical normal interval so we can revert from a
        # fast-poll window even if the test harness stubs out
        # DataUpdateCoordinator.__init__ (where update_interval lives).
        self._normal_update_interval: timedelta = timedelta(seconds=SCAN_INTERVAL_SECONDS)
        # User-supplied counter baselines persisted in .storage. Used to
        # mask cloud counters that the firmware silently stops pushing.
        # See local_baseline.py docstring for the full diagnostic trail.
        self.local_baseline = LocalBaselineStore(hass, dsn, on_change=self._invalidate_baseline_masking)
        self._baseline_loaded: bool = False

    def request_fast_poll(self, duration_s: float = 60.0, interval_s: float = 5.0) -> None:
        """Shorten the polling interval for a bounded window.

        Idempotent: a second call within the existing window extends the
        deadline to ``monotonic() + duration_s`` (does not stack). The
        normal 60s interval is restored automatically by the next
        ``_async_update_data`` after the deadline.
        """
        if duration_s <= 0 or interval_s <= 0:
            return
        deadline = monotonic() + duration_s
        # Extend or arm the window
        self._fast_poll_until = max(self._fast_poll_until or 0.0, deadline)
        # An explicit fast-poll window supersedes active-state polling
        self._active_polling = False
        self.update_interval = timedelta(seconds=interval_s)
        _LOGGER.debug(
            "Fast poll requested: interval=%ds for %.0fs (until monotonic=%.1f)",
            interval_s,
            duration_s,
            deadline,
        )

    async def async_refresh_after_command(
        self,
        duration_s: float = 90.0,
        interval_s: float = 5.0,
    ) -> None:
        """Refresh immediately after a user command, then fast-poll.

        Ayla 201 means "cloud accepted", NOT "machine received". The machine
        pushes its fresh monitor datapoint within seconds when awake, but a
        lazy 60s poll hides that. This helper fires a refresh right away so
        the UI reflects the command, and arms the fast-poll window so the
        follow-up transitions are captured.
        """
        self.request_fast_poll(duration_s=duration_s, interval_s=interval_s)
        await self.async_request_refresh()

    # ── transient-error retry (issue #46) ──────────────────────────────

    async def _async_fetch_with_retry(self, label: str, func: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking cloud fetch, retrying one transient failure.

        A single ``requests`` ConnectionError on the Ayla ADS used to bubble
        out of the whole refresh and mark every entity unavailable for the
        next 60s (issue #46). One extra attempt after a short pause absorbs
        those one-off hiccups.

        Only the full-refresh ``get_properties`` fetch goes through here:
        ``api.get_status`` converts every transport failure into a
        ``DeLonghiApiError`` inside its own ``@_retry`` decorator and then
        swallows it (returning ``status=UNKNOWN``), so a retry wrap around
        it could never fire.

        Auth errors are never retried: they must reach
        :class:`ConfigEntryAuthFailed` immediately so HA opens the reauth
        flow. ``DeLonghiUnsupportedError`` (definitive 404) is likewise not
        worth a second attempt.
        """
        try:
            return await self.hass.async_add_executor_job(func, *args)
        except (DeLonghiApiError, requests.RequestException) as err:
            if isinstance(err, DeLonghiUnsupportedError):
                raise
            _LOGGER.debug(
                "%s failed (%s) — retrying once in %.0fs before declaring the cloud unreachable",
                label,
                sanitize(err),
                self._transient_retry_delay,
            )
            await asyncio.sleep(self._transient_retry_delay)
            return await self.hass.async_add_executor_job(func, *args)

    # ── LAN monitor overlay (issue #50) ────────────────────────────────

    def _lan_monitor_status(self) -> dict[str, Any] | None:
        """Parse the monitor the machine pushed on the LAN socket.

        Returns the parsed datapoint (machine_state / alarms / profile /
        action / progress / monitor_raw) or ``None`` when there is nothing
        trustworthy to use: no server, stale session, no monitor pushed yet,
        or an undecodable payload. A bad LAN frame must never break a refresh
        cycle — the caller keeps the cloud values.
        """
        server = self._lan_server
        if server is None:
            return None
        try:
            if not server.is_session_alive(LAN_SESSION_STALE_SECONDS):
                return None
            received_at = self._lan_monitor_received_at
            if received_at is None or monotonic() - received_at > LAN_MONITOR_MAX_AGE_SECONDS:
                # Cached frame too old (or never timestamped): a live
                # handshake does not make it fresh (issue #148 — the same
                # frame was re-served as current LAN state for ~35h).
                return None
            for name in LAN_MONITOR_PROPERTIES:
                value = self._lan_properties.get(name)
                if not value:
                    continue
                parsed = self.api.parse_monitor_value(value)
                if parsed:
                    return parsed
        except Exception:  # noqa: BLE001 — LAN data is an optimisation, never fatal
            _LOGGER.debug("LAN monitor overlay skipped (parse/session error)", exc_info=True)
        return None

    @staticmethod
    def _merge_lan_overlay(status: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
        """Copy the parsed LAN datapoint over a status dict (no mutation)."""
        merged = dict(status)
        for key in _LAN_MONITOR_STATUS_KEYS:
            if key in overlay:
                merged[key] = overlay[key]
        merged["monitor_source"] = "lan"
        return merged

    def _apply_lan_monitor(self, status: dict[str, Any]) -> dict[str, Any]:
        """Overlay a live LAN monitor on top of the (possibly stale) cloud status.

        When the LAN value matches the cloud value the result is identical to
        ``status``, so models with a healthy cloud monitor are unaffected.

        Stickiness (issue #50): once a LAN overlay has been applied it is
        kept on later polls whose LAN session went stale, as long as the
        cloud monitor raw has not moved since the overlay was applied. A
        frozen cloud datapoint is no evidence of a state change, and
        dropping the overlay there would flicker machine_state
        Ready→Off→Ready every time the machine's push gap crosses
        LAN_SESSION_STALE_SECONDS (one recorder row per flip — the #45
        regression this avoids). The overlay is dropped only when the cloud
        monitor changes again (fresh cloud evidence) or when a newer LAN
        frame supersedes it.
        """
        cloud_raw = status.get("monitor_raw")
        overlay = self._lan_monitor_status()
        if overlay:
            self._lan_sticky = overlay
            # Age is anchored to the push, never to this re-application.
            self._lan_sticky_at = self._lan_monitor_received_at or monotonic()
            self._lan_sticky_cloud_raw = cloud_raw
            return self._merge_lan_overlay(status, overlay)
        sticky = self._lan_sticky
        if sticky is not None and monotonic() - self._lan_sticky_at > LAN_MONITOR_MAX_AGE_SECONDS:
            # Expired (issue #148): drop it so the cloud staleness rules
            # (alarm suppression, monitor_stale) apply again instead of a
            # days-old frame masquerading as live LAN truth.
            _LAN_LOGGER.warning(
                "LAN monitor frame is %.0f min old with no fresh push — dropping sticky overlay",
                (monotonic() - self._lan_sticky_at) / 60,
            )
            self._lan_sticky = None
            sticky = None
        if sticky is not None and (self._lan_sticky_cloud_raw is None or cloud_raw == self._lan_sticky_cloud_raw):
            # Session stale but the cloud has not moved since the last LAN
            # frame was applied: frozen cache, keep the LAN truth. A None
            # sticky raw means the overlay came from a socket push before
            # any poll observed the cloud — accept it and pin the raw now.
            self._lan_sticky_cloud_raw = cloud_raw
            return self._merge_lan_overlay(status, sticky)
        return status

    def _apply_lan_monitor_to_data(self, data: dict[str, Any], overlay: dict[str, Any] | None = None) -> dict[str, Any]:
        """Same overlay, mapped onto the coordinator ``data`` dict keys."""
        if overlay is None:
            overlay = self._lan_monitor_status()
        if not overlay:
            return data
        merged = dict(data)
        if "machine_state" in overlay:
            merged["machine_state"] = overlay["machine_state"]
        if "action" in overlay:
            merged["monitor_action"] = overlay["action"]
        if "progress" in overlay:
            merged["monitor_progress"] = overlay["progress"]
        for key in ("alarms", "alarm_word", "profile", "accessory", "monitor_raw"):
            if key in overlay:
                merged[key] = overlay[key]
        # Issue #47: the switch's power-on confirmation reads the embedded
        # monitor clock straight off ``data``; a LAN frame is the freshest
        # source for it, so the overlay overwrites the cloud value.
        if "monitor_ts" in overlay:
            merged["monitor_ts"] = overlay["monitor_ts"]
        merged["monitor_source"] = "lan"
        # A datapoint that just arrived over the socket is by definition fresh.
        merged["monitor_stale"] = False
        merged["monitor_both_stale"] = False
        return merged

    async def async_get_status(self) -> dict[str, Any]:
        """Fresh status dict with the LAN monitor overlaid when available.

        Never raises: a cloud wobble must not block a brew. The pre-brew
        safety check treats an unknown state as "send anyway", exactly like
        ``api.get_status`` does when its own fetch fails.
        """
        status: dict[str, Any] = {}
        try:
            status = await self.hass.async_add_executor_job(self.api.get_status, self.dsn)
        except (DeLonghiApiError, DeLonghiAuthError) as err:
            _LOGGER.debug("Status fetch failed (%s), falling back to LAN/unknown state", sanitize(err))
        except Exception:  # noqa: BLE001 — caller decides what to do with an unknown state
            _LOGGER.exception("Unexpected error fetching status")
        if not isinstance(status, dict):
            status = {}
        return self._apply_lan_monitor(status)

    # ── brew delivery (issue #50) ──────────────────────────────────────

    async def async_send_brew_command(self, brew_cmd: bytes) -> tuple[bool, asyncio.Event | None]:
        """Deliver a brew command on the LAN when the machine polls us.

        On DL-millcore (PrimaDonna Soul) the machine ignores the brew pushed
        through the cloud ``data_request`` while it happily executes the same
        ECAM frame served on its LAN poll, so LAN wins whenever the session
        is alive. Cloud remains the fallback.
        """
        fetched = await self.send_command_lan(brew_cmd, return_fetch_event=True, brew=True)
        if fetched:
            _LOGGER.info("Brew command queued on LAN socket (cloud data_request skipped)")
            return True, fetched
        sent = await self.hass.async_add_executor_job(self.api.send_command, self.dsn, brew_cmd)
        return sent, None

    async def async_cancel_brew(self) -> bool:
        """Cancel the current operation, LAN-first with cloud fallback.

        Issue #159: on DL-millcore the machine ignores the cancel pushed
        through the cloud ``data_request`` — the same reason brews go
        LAN-first (issue #50) — so the cancel frame is queued on the LAN
        socket whenever the session is alive. The frame is byte-identical
        to the one the cloud path has always sent; only the transport
        changes. The #148 queue TTL applies, so a cancel the module never
        picks up is dropped instead of landing minutes later on whatever
        operation happens to be running by then.

        Field result on 1.9.22: the module did pick the both-shapes
        payload up (command GET 13.8 s after queueing, 257-byte payload),
        but the drink poured to 100% — no echo, no action 16. The cancel
        is therefore queued as a single ``data_request`` property without
        the app_id tail (``shape=False``), the reporter's requested first
        step to separate the packet format from the stop frame itself.
        The ``0x83 0xF0`` stop frame stays unimplemented until this shape
        has a field result, so the two variables are not changed at once.
        """
        cancel_cmd = self.api.build_cancel_command()
        # Only the data_request shape is forced: app_data_request keeps
        # its historical single packet, app_id included.
        single_shape = False if self.api._cmd_property == "data_request" else None  # noqa: SLF001
        if await self.send_command_lan(cancel_cmd, ttl_guard=True, shape=single_shape):
            _LOGGER.info("Cancel queued on LAN socket (cloud data_request skipped)")
            return True
        return await self.hass.async_add_executor_job(self.api.cancel_brew, self.dsn)

    async def async_brew(self, beverage_key: str, profile: int) -> bool:
        """Build a brew command from the machine recipe and deliver it.

        The pre-brew safety check runs first, against the LAN-corrected
        status, so a stale cloud monitor can no longer refuse a valid brew
        (issue #50).
        """
        status = await self.async_get_status()
        brew_cmd = await self.hass.async_add_executor_job(
            self.api.build_brew_command, self.dsn, beverage_key, profile, status
        )
        sent, fetched = await self.async_send_brew_command(brew_cmd)
        if sent:
            self._schedule_brew_ack(brew_cmd, fetched)
        return sent

    def _schedule_brew_ack(self, brew_cmd: bytes, fetched: asyncio.Event | None = None) -> None:
        """Arm the #84 verify-and-retry watcher for a freshly sent brew.

        A new brew cancels a verifier still pending from a previous press,
        so two resend timers can never race against the machine.
        """
        if self._brew_ack_task is not None and not self._brew_ack_task.done():
            self._brew_ack_task.cancel()
        verifier = (
            self._async_verify_lan_shape(brew_cmd, fetched)
            if isinstance(fetched, BrewReceipt)
            else self._async_verify_brew_ack(brew_cmd, fetched)
        )
        self._brew_ack_task = self.hass.async_create_background_task(
            verifier,
            name=f"delonghi_brew_ack_{self.dsn}",
        )

    async def _async_verify_brew_ack(self, brew_cmd: bytes, fetched: asyncio.Event | None = None) -> None:
        """Resend a brew once if the machine never acknowledged it (issue #84).

        The cloud answers 201 as soon as it accepts the frame, but after
        idle the machine sometimes swallows the first command outright —
        the #47 pattern on the brew path. The raw monitor is the witness:
        during extraction its progress bytes move even while the state
        byte stays Ready (#83), so *any* change proves the machine took
        the command. If not one byte moves within the timeout, the frame
        was swallowed: resend the identical command exactly once.

        Without a baseline monitor there is no witness — stay silent
        rather than risk a double brew on an unverifiable send.
        """
        baseline = (getattr(self, "data", None) or {}).get("monitor_raw")
        if not baseline:
            _LOGGER.debug("Brew ack verify skipped: no monitor baseline to compare against")
            return
        if fetched is not None:
            try:
                await asyncio.wait_for(fetched.wait(), timeout=self._brew_ack_timeout)
            except TimeoutError:
                # No machine poll fetched the queued command; re-queueing it
                # could make a delayed first poll execute the brew twice.
                return
        # Do not depend on the caller having armed fast polling: the verdict
        # needs the cloud pushes to actually reach self.data.
        self.request_fast_poll(
            duration_s=self._brew_ack_timeout + 2 * self._brew_ack_poll,
            interval_s=self._brew_ack_poll,
        )
        deadline = monotonic() + self._brew_ack_timeout
        while monotonic() < deadline:
            await asyncio.sleep(self._brew_ack_poll)
            if (getattr(self, "data", None) or {}).get("monitor_raw") != baseline:
                return  # monitor moved — the machine took the command
        _LOGGER.warning(
            "Machine did not acknowledge brew (monitor static for %.0fs) — resending once (issue #84)",
            self._brew_ack_timeout,
        )
        try:
            await self.async_send_brew_command(brew_cmd)
        except (DeLonghiApiError, DeLonghiAuthError) as err:
            _LOGGER.warning("Brew resend failed: %s", sanitize(err))

    def _snapshot_brew_receipt(self, receipt: BrewReceipt) -> None:
        server = self._lan_server
        receipt.polled_at = monotonic()
        receipt.session = server.session if server is not None else None
        receipt.epoch = server.activity_epoch if server is not None else None
        status = self._lan_monitor_status()
        receipt.monitor_raw = status.get("monitor_raw") if status else None
        receipt.response = self._lan_properties.get("data_response")
        receipt.ambiguous = (
            receipt.session is None
            or not status
            or status.get("machine_state") != "Ready"
            or not receipt.monitor_raw
            or receipt.response is None
        )
        self._active_shape_receipt = receipt

    def _observe_brew_receipt(self, name: str, value: Any) -> None:
        receipt = self._active_shape_receipt
        if receipt is None or not receipt.is_set():
            return
        if monotonic() - receipt.polled_at > self._shape_ack_timeout:
            receipt.ambiguous = True
            return
        if name in {"data_response", "app_data_response"}:
            if value is None or value == receipt.response or monotonic() - receipt.polled_at > 5:
                receipt.ambiguous = True
            else:
                receipt.accepted = True
        elif name in LAN_MONITOR_PROPERTIES:
            try:
                status = self.api.parse_monitor_value(value) if value else None
            except Exception:  # noqa: BLE001
                status = None
            if not isinstance(status, dict) or not status.get("monitor_raw"):
                receipt.ambiguous = True
            elif status.get("machine_state") != "Ready":
                receipt.accepted = True
            elif status.get("monitor_raw") != receipt.monitor_raw:
                receipt.ambiguous = True
            else:
                receipt.last_ready_at = monotonic()
        if receipt.accepted and not receipt.ambiguous:
            self._remember_brew_shape(receipt.shape)

    def _remember_brew_shape(self, shape: bool) -> None:
        self._lan_brew_shape = shape
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        shapes = entry.data.get("lan_brew_shapes", {})
        shapes = dict(shapes) if isinstance(shapes, dict) else {}
        if shapes.get(self.dsn) is shape:
            return
        shapes[self.dsn] = shape
        try:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, "lan_brew_shapes": shapes})
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not persist LAN brew shape", exc_info=True)

    def _shape_retry_allowed(self, receipt: BrewReceipt) -> bool:
        server = self._lan_server
        if receipt.accepted or receipt.ambiguous or not receipt.is_set() or server is None:
            return False
        data = getattr(self, "data", None) or {}
        if data.get("machine_state") not in (None, "Ready"):
            return False
        if data.get("monitor_raw") not in (None, receipt.monitor_raw):
            return False
        if (
            server.session is not receipt.session
            or server.activity_epoch != receipt.epoch
            or not self.lan_session_alive()
        ):
            return False
        status = self._lan_monitor_status()
        return bool(
            status
            and status.get("machine_state") == "Ready"
            and status.get("monitor_raw") == receipt.monitor_raw
            and receipt.last_ready_at > receipt.polled_at
            and monotonic() - receipt.last_ready_at <= 15
        )

    async def _async_verify_lan_shape(self, brew_cmd: bytes, receipt: BrewReceipt) -> None:
        try:
            await asyncio.wait_for(receipt.wait(), timeout=self._shape_ack_timeout)
        except TimeoutError:
            return
        deadline = receipt.polled_at + self._shape_ack_timeout
        while monotonic() < deadline:
            data = getattr(self, "data", None) or {}
            if data.get("machine_state") not in (None, "Ready") or data.get("monitor_raw") not in (
                None,
                receipt.monitor_raw,
            ):
                receipt.ambiguous = True
            if receipt.accepted or receipt.ambiguous or not self.lan_session_alive():
                return
            await asyncio.sleep(min(self._shape_ack_poll, max(0, deadline - monotonic())))
        if receipt.retry_queued or not self._shape_retry_allowed(receipt):
            return
        receipt.retry_queued = True
        await self.send_command_lan(
            brew_cmd,
            return_fetch_event=True,
            brew=True,
            shape=not receipt.shape,
            retry_guard=lambda: self._shape_retry_allowed(receipt),
        )

    def mark_profile_selection(self, pid: int) -> None:
        """Record an HA-side profile selection (called by select.py).

        This is the ONLY way ``selected_profile`` becomes an explicit choice
        besides a restore from the config entry, and it is persisted so the
        choice survives a restart without re-sending a selection command
        (issue #78). Nothing here needs a grace window any more: the poll
        tracking never writes ``selected_profile``, so the cloud echo of this
        very command cannot overwrite it (PR #79 review).
        """
        self.selected_profile = pid
        self._persist_selected_profile(pid)

    def _persist_selected_profile(self, pid: int) -> None:
        """Store the explicit profile choice on the config entry (best-effort)."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        if entry.data.get(CONF_SELECTED_PROFILE) == pid:
            return
        new_data = {**entry.data, CONF_SELECTED_PROFILE: pid}
        try:
            self.hass.config_entries.async_update_entry(entry, data=new_data)
        except Exception:  # noqa: BLE001 — persistence is best-effort; selection still works this session
            _LOGGER.debug("Could not persist selected_profile=%s", pid)

    def resolve_profile(self) -> int | None:
        """Single source of truth for the profile to use (issue #78).

        Precedence between the two distinct notions (PR #79 review):

        1. ``selected_profile`` — the user's EXPLICIT choice (persisted on the
           config entry, or set via ``mark_profile_selection``). It never
           changes on its own.
        2. ``_auto_profile`` — the AUTOMATIC default observed from the machine
           (fresh cloud ``active_profile`` agreeing with the monitor byte, or
           whichever of the two is the only usable signal). Only consulted while
           no explicit choice exists.

        Both must pass ``_valid_slot`` (a whole number in 1..5) to be returned,
        so a corrupt or out-of-range value can never reach a brew command.
        ``None`` when neither is known: callers must then ask for an explicit
        profile instead of silently defaulting to slot 1. The select entity and
        every implicit brew/recipe-sync path call this, so they can never
        disagree on the target slot.
        """
        if _valid_slot(self.selected_profile):
            return self.selected_profile
        if _valid_slot(self._auto_profile):
            return self._auto_profile
        return None

    def _invalidate_baseline_masking(self, changed: set[str]) -> None:
        """Discard streaks tied to edited or removed baselines."""
        data = getattr(self, "data", None)
        published = data.get("baseline_masking") if isinstance(data, dict) else None
        for key in changed:
            self._baseline_revisions[key] = self._baseline_revisions.get(key, 0) + 1
            self._baseline_mask_streak.pop(key, None)
            if isinstance(published, dict):
                published.pop(key, None)

    def _track_baseline_masking(self, counters: dict[str, Any], observed_revisions: dict[str, int]) -> None:
        """Count full refreshes where the cloud stays under a local baseline.

        Being under a baseline is normal at first — the baseline is a manual
        entry read off the touchscreen, so it starts ahead of a cloud the
        firmware stopped updating. What matters is that it never catches up:
        that is when the sensor is showing a number nobody is measuring
        (issue #90). Only full refreshes parse counters, so one tick here is
        one ``FULL_REFRESH_INTERVAL``.

        A key drops out as soon as the cloud reaches the baseline. A sample
        requested before a baseline edit cannot count toward its new streak.
        """
        fresh: dict[str, int] = {}
        for key in self.local_baseline.all_keys():
            if observed_revisions.get(key) != self._baseline_revisions.get(key):
                continue
            baseline = self.local_baseline.get(key)
            if baseline is None:
                continue
            cloud = counters.get(key)
            # Non-numeric cloud values (parse_counters keeps raw strings)
            # cannot be compared — treat them as masked, same as merge().
            masked = not isinstance(cloud, (int, float)) or isinstance(cloud, bool) or cloud < baseline
            if masked:
                fresh[key] = self._baseline_mask_streak.get(key, 0) + 1
        self._baseline_mask_streak = fresh

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API."""
        try:
            now = monotonic()

            # Lazy-load persisted local baselines on the first refresh.
            # async_load is idempotent so this is safe to call every cycle,
            # but the explicit flag avoids a no-op await in the hot path.
            if not self._baseline_loaded:
                await self.local_baseline.async_load()
                self._baseline_loaded = True

            # Revert to the normal interval once the fast-poll window has
            # elapsed. We do it here (top of the cycle) so the deadline
            # check naturally aligns with refresh boundaries.
            if self._fast_poll_until is not None and now > self._fast_poll_until:
                _LOGGER.debug("Fast poll window expired, reverting to %ds interval", SCAN_INTERVAL_SECONDS)
                self.update_interval = self._normal_update_interval
                self._fast_poll_until = None

            # Adaptive active-state polling: transient machine states change
            # the monitor byte every few seconds, so we shorten the interval
            # automatically. Settled states (Ready/Off/…) revert to 60s. This
            # runs AFTER the fast-poll expiry check so an explicit
            # request_fast_poll() window (5s interval) always wins.
            prev = getattr(self, "data", None)
            machine_state_now: str = prev.get("machine_state", "Unknown") if isinstance(prev, dict) else "Unknown"
            should_poll_active = machine_state_now in ACTIVE_MACHINE_STATES
            if should_poll_active and not self._active_polling and self._fast_poll_until is None:
                self._active_polling = True
                self.update_interval = timedelta(seconds=ACTIVE_SCAN_INTERVAL_SECONDS)
                _LOGGER.debug(
                    "Machine in '%s' — switching to %ds active polling", machine_state_now, ACTIVE_SCAN_INTERVAL_SECONDS
                )
            elif not should_poll_active and self._active_polling:
                self._active_polling = False
                if self._fast_poll_until is None:
                    self.update_interval = self._normal_update_interval
                    _LOGGER.debug(
                        "Machine settled ('%s') — reverting to %ds polling", machine_state_now, SCAN_INTERVAL_SECONDS
                    )

            need_full = (now - self._last_full_refresh) >= FULL_REFRESH_INTERVAL
            counters = self._cached_counters
            counters_updated_at = self._cached_counters_updated_at

            # Read status (monitor property from cloud cache), then overlay
            # the monitor the machine pushes on the LAN socket when that
            # session is alive. On DL-millcore / PrimaDonna Soul the cloud
            # datapoint only refreshes while the Coffee Link app is open, so
            # cloud-only state is frozen (issue #50).
            #
            # Deliberately NOT wrapped in _async_fetch_with_retry (#46):
            # api.get_status swallows every transport/parse failure inside
            # its own except block and returns status=UNKNOWN, so the retry
            # could never fire here. The #46 retry lives on the full-refresh
            # get_properties call below — the only fetch in this cycle that
            # can still raise.
            status: dict[str, Any] = await self.hass.async_add_executor_job(self.api.get_status, self.dsn)
            self._last_cloud_monitor_raw = status.get("monitor_raw")
            cloud_monitor_raw = self._last_cloud_monitor_raw
            status = self._apply_lan_monitor(status)

            # Profile observation (issue #78, PR #79 review).
            #
            # What the machine reports feeds the AUTOMATIC default ONLY. An
            # explicit choice (``selected_profile``: restored from the config
            # entry, or set by ``mark_profile_selection``) is never seeded,
            # followed or cleared here — it changes only when the user changes
            # or clears it. That is why no grace window is needed any more: an
            # echo of our own command has nothing to overwrite.
            #
            # ``fresh`` is the per-poll cloud ``active_profile`` (d286), the only
            # signal of a touchscreen switch; the full-refresh cache is never a
            # transition signal. ``mon`` is the monitor byte, which lags and
            # reports the last-brewed profile (the original F-COORD-01 stomping
            # bug) — so it is a default on its own, never a follow trigger.
            fresh = status.get("active_profile")
            mon = status.get("profile", 0)
            fresh_ok = _valid_slot(fresh)
            # Compute the candidate automatic target into locals; the COMMIT
            # happens only at the successful return below, so a poll whose
            # full-refresh later raises never advances the target (numanx11 #79
            # r3: a failed poll must not make resolve() disagree with the last
            # good published observation).
            if self.selected_profile is not None:
                cand_auto = self._auto_profile  # explicit choice: observations do not touch it
                cand_baseline = self._last_d286
            else:
                # Automatic mode. The conflict/agreement rule lives in
                # _auto_target_from (shared with the LAN push so resolve() and
                # the published observation can never disagree).
                cand_auto = _auto_target_from(fresh, mon)
                if fresh_ok:
                    # Keep the cloud baseline current even during a conflict, so
                    # a later agreement is measured against the latest reading.
                    if self._last_d286 is not None and fresh != self._last_d286 and cand_auto == fresh:
                        _LOGGER.info(
                            "Profile %d seen from machine (cloud changed from %s) — following",
                            fresh,
                            self._last_d286,
                        )
                    cand_baseline = fresh
                else:
                    # Read gap (UNKNOWN, or a firmware that never publishes
                    # d286): re-baseline so the next sighting is a first
                    # observation, not a transition out of a stale value.
                    cand_baseline = None

            # MQTT keepalive — ping every 4 min to prevent cloud session expiry.
            # Without this, the MQTT session dies after ~5 min and commands
            # (including power on) never reach the machine.
            #
            # On models where app_device_connected is unsupported (PrimaDonna Soul
            # et al.), ping_connected returns False immediately. We fall back to
            # request_monitor (ECAM 0x84) which is idempotent and works on all
            # models — it asks the machine to push its monitor data, which also
            # keeps the cloud session alive and refreshes sensor values.
            need_keepalive = (now - self._last_keepalive) >= MQTT_KEEPALIVE_INTERVAL
            if need_keepalive and not need_full:  # full refresh already pings
                try:
                    ping_ok = await self.hass.async_add_executor_job(self.api.ping_connected, self.dsn)
                    if not ping_ok:
                        _LOGGER.debug("ping_connected unsupported, falling back to request_monitor")
                        await self.hass.async_add_executor_job(self.api.request_monitor, self.dsn)
                    self._last_keepalive = now
                    if self._keepalive_failures:
                        _LOGGER.info("MQTT keepalive recovered after %d failures", self._keepalive_failures)
                    self._keepalive_failures = 0
                    _LOGGER.debug("MQTT keepalive sent")
                except (DeLonghiApiError, DeLonghiAuthError, requests.RequestException) as err:
                    # requests.RequestException (e.g. a raw Ayla ReadTimeout from the
                    # ping POST) is best-effort here, not fatal: the status was already
                    # read this cycle, so a slow keepalive ping must not blank the
                    # entities (issue #73 — observed ~4/day, last log frame
                    # "ping_connected: trying …"). Counted as a keepalive miss below.
                    self._keepalive_failures += 1
                    # Ramp the log level once the cloud has stopped answering for a while.
                    # Single miss = debug (cloud wobbles happen); 3 in a row = warning
                    # (user-visible in HA logs); ≥5 = error, hints at expired token or
                    # Ayla outage. The full refresh path still runs independently so
                    # we do not raise UpdateFailed — sensors stay populated from cache.
                    if self._keepalive_failures == 3:
                        _LOGGER.warning(
                            "MQTT keepalive failing (3 consecutive) — cloud session may be dead: %s",
                            err,
                        )
                    elif self._keepalive_failures >= 5 and self._keepalive_failures % 5 == 0:
                        _LOGGER.error(
                            "MQTT keepalive still failing after %d attempts — commands will likely stall; check token/cloud status: %s",
                            self._keepalive_failures,
                            err,
                        )
                    else:
                        _LOGGER.debug("MQTT keepalive failed (%d), will retry next cycle", self._keepalive_failures)

            # Full refresh: ping + properties fetch for everything
            if need_full:
                _LOGGER.debug("Full refresh (single properties fetch)")

                # Force the machine to push ALL properties (not just monitor).
                # ping_connected on supported models, request_monitor as universal fallback.
                wake_ok = False
                try:
                    ping_ok = await self.hass.async_add_executor_job(self.api.ping_connected, self.dsn)
                    if not ping_ok:
                        _LOGGER.debug("ping_connected unsupported, falling back to request_monitor")
                        await self.hass.async_add_executor_job(self.api.request_monitor, self.dsn)
                    wake_ok = True
                except (DeLonghiApiError, DeLonghiAuthError, requests.RequestException):
                    # Same as the keepalive path: a ping transport timeout is best-effort,
                    # the properties fetch below still runs (issue #73).
                    _LOGGER.debug("Refresh wake failed, continuing with cached data")

                # Single fetch of ALL properties — shared by counters, profiles, beans, beverages
                observed_baseline_revisions = self._baseline_revisions.copy()
                all_props: dict[str, Any] = await self._async_fetch_with_retry(
                    "get_properties", self.api.get_properties, self.dsn
                )
                self._last_all_props = all_props

                # Parse everything from the single fetch
                counters = self.api.parse_counters(all_props)
                # Issue #135: read the stamps from the same fetch, before any
                # later parse call overwrites the provenance.
                counters_updated_at = self.api.parse_counter_freshness(all_props)

                if not self.beverages:
                    self.beverages = self.api.parse_available_beverages(all_props)
                    self.custom_recipe_names = self.api.get_custom_recipe_names()

                self._cached_profiles = self.api.parse_profiles(all_props)
                self._cached_beans = self.api.parse_bean_systems(all_props)
                self._cached_bean_system_par = self.api.parse_bean_system_par(all_props)

                # Identify the model once via TranscodeTable (audit m1) —
                # previously fetch_transcode_table/identify_model were never
                # called, leaving api.model_info None and the model_name hint
                # branch in _detect_contentstack_pattern dead. Runs on the
                # executor: it performs a blocking HTTP POST (HA strict mode
                # rejects blocking calls inside the event loop).
                if not self._model_identified:
                    await self.hass.async_add_executor_job(self.api.fetch_transcode_table)
                    self.api.identify_model(all_props)
                    self._model_identified = True

                # Fetch LAN config once (first full refresh only)
                if self._lan_config is None:
                    self._lan_config = await self.hass.async_add_executor_job(self.api.get_lan_config, self.dsn)

                # Start LAN server once if the machine supports it
                if not self._lan_start_attempted and self._lan_config:
                    await self._try_start_lan()

                # ContentStack: fetch drink catalog + bean adapt once
                # (gated by the failure backoff — see _load_contentstack)
                if not self._contentstack_loaded and now >= self._cs_next_retry:
                    await self._load_contentstack()

                # Only a wake that actually reached the machine counts as a keepalive.
                # A timed-out wake must NOT reset the heartbeat freshness, or the next
                # poll skips an overdue keepalive (issue #73 review, numanx11).
                if wake_ok:
                    self._last_keepalive = now
                    if self._keepalive_failures:
                        _LOGGER.info(
                            "MQTT keepalive recovered via full refresh after %d failures",
                            self._keepalive_failures,
                        )
                    self._keepalive_failures = 0
                else:
                    self._keepalive_failures += 1

            # Track CLOUD monitor staleness — if the cloud raw never
            # changes, alarms from it are unreliable. The clock must run on
            # the pre-overlay cloud raw, never on the post-overlay one
            # (issue #148 follow-up): the LAN frame and its cloud twin
            # differ (embedded timestamps 1 s apart in the report), so
            # tracking the served raw reset this clock twice — when the
            # overlay was applied and again when it expired and the frozen
            # cloud frame came back. The reporter measured exactly that:
            # overlay expired 11:49 with timed_out still False, and the
            # cloud frame only counted as stale at 12:34, a second full
            # 45 min later. LAN freshness has its own clock
            # (_lan_monitor_received_at); the two sources age independently.
            monitor_raw = cloud_monitor_raw
            if monitor_raw and monitor_raw == self._last_monitor_raw:
                self._monitor_stale_count += 1
            else:
                self._monitor_stale_count = 0
                self._monitor_last_changed = monotonic()
            self._last_monitor_raw = monitor_raw

            # Detect prolonged staleness — machine probably off
            stale_duration = now - self._monitor_last_changed
            monitor_timed_out = stale_duration > self._monitor_stale_timeout

            # Suppress alarms when monitor is unreliable:
            # - timed out (30+ min unchanged) AND machine assumed off, OR
            # - no cloud status (model has no app_device_status — monitor always cached)
            # Note: stale monitor alone is normal when machine is idle (cloud=RUN)
            # Neither rule applies when the monitor came from the LAN socket:
            # the machine pushed it itself, so it is fresh evidence regardless
            # of what the cloud cache or app_device_status says (issue #50).
            alarms = status.get("alarms", [])
            alarm_word = status.get("alarm_word")
            cloud_status = status.get("status", "UNKNOWN")
            monitor_from_lan = status.get("monitor_source") == "lan"
            no_cloud = cloud_status == "UNKNOWN"
            if not monitor_from_lan and (monitor_timed_out or no_cloud) and alarms:
                _LOGGER.debug(
                    "Suppressing %d alarms (timed_out=%s, no_cloud=%s)",
                    len(alarms),
                    monitor_timed_out,
                    no_cloud,
                )
                alarms = []
                alarm_word = None

            # Override machine state to Off only when the cloud session is live
            # (RUN) and the monitor has been idle past the timeout. With cloud=RUN
            # we trust that an idle monitor = idle machine. With cloud=SYNC the
            # MQTT keep-alive is dead and we have *no evidence* about the physical
            # state — last known monitor wins (likely "Ready" frozen from before
            # the session died). Pretending to know "Off" here misleads the
            # switch entity into logging fake "monitor confirmed Off state"
            # right after a turn_off, even though the command never reached the
            # machine (cloud accepted, MQTT never relayed).
            # Skipped when the monitor is LAN-sourced: a live LAN session
            # proves the machine is awake and its last pushed frame says
            # Ready/Brewing outright, so "unchanged for 45 min" means "idle",
            # not "off".
            machine_state = status.get("machine_state", "Unknown")
            if (
                monitor_timed_out
                and not monitor_from_lan
                and cloud_status == "RUN"
                and machine_state not in ("Unknown", "Off")
            ):
                _LOGGER.debug(
                    "Monitor unchanged for %.0f min (cloud=RUN), assuming machine is Off",
                    stale_duration / 60,
                )
                machine_state = "Off"

            # Pre-seed inverted alarm bits when machine is in a normal state.
            # If the machine is Ready/Brewing/etc, inverted bits that are SET
            # mean the component is present (tank, grid). This avoids the
            # cold-boot problem where HA starts with tank already missing
            # and never sees bit=1 to "validate" the sensor.
            if alarm_word is not None and machine_state in ("Ready", "Brewing", "Heating"):
                for bit in (13, 18):  # Water Tank Missing, Grid Missing
                    if alarm_word & (1 << bit):
                        self.seen_alarm_bits.add(bit)

            # Build diagnostic dump if enabled. A dump is an observation aid: it
            # must never cost the refresh that produced it. Since #94 the
            # full-refresh clock is committed at the end of this block, so a
            # raise here would leave the heavy path due and re-run it on the
            # next poll — and Home Assistant applies no backoff of its own
            # unless the failure carries an explicit retry_after.
            if self.diagnostic_mode and self._last_all_props:
                try:
                    self._last_diagnostic = get_diagnostic_dump(self._last_all_props, counters, status)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Diagnostic dump failed; refresh continues", exc_info=True)

            # Commit the automatic target only now that the whole refresh has
            # succeeded (numanx11 #79 r3): a poll that raised earlier leaves the
            # last good target in place, so resolve() never runs ahead of the
            # published observation.
            if self.selected_profile is None:
                self._auto_profile = cand_auto
                self._last_d286 = cand_baseline

            # The published active profile must PRESERVE an absence rather than
            # invent slot 1 (issue #78): a fresh cloud slot that is a real one
            # wins, otherwise the full-refresh cache, otherwise ``None``.
            published_active = status.get("active_profile")
            if not _valid_slot(published_active):
                cached_active = self._cached_profiles.get("active")
                published_active = cached_active if _valid_slot(cached_active) else None

            result = {
                "status": status.get("status", "UNKNOWN"),
                "machine_state": machine_state,
                "monitor_action": status.get("action"),
                "monitor_progress": status.get("progress"),
                "alarms": alarms,
                "alarm_word": alarm_word,
                "monitor_stale": monitor_timed_out,
                # Both sources stale (#148): the cloud frame timed out AND
                # no LAN push is fresh either, so the exposed state is a
                # frozen frame, not evidence. Distinct from monitor_stale
                # (cloud clock only — a fresh LAN push keeps the state
                # trustworthy while the cloud cache sits frozen).
                "monitor_both_stale": monitor_timed_out
                and (
                    self._lan_monitor_received_at is None
                    or monotonic() - self._lan_monitor_received_at > LAN_MONITOR_MAX_AGE_SECONDS
                ),
                # "lan" when the state above came from the machine's own
                # socket push rather than the cloud cache (issue #50) —
                # surfaced for diagnostics and for the sensor entities.
                "monitor_source": status.get("monitor_source", "cloud"),
                # Issue #47 — the power-on confirmation needs to tell a fresh
                # monitor from a frozen one, and the only witnesses it has are
                # the frame itself and the clock embedded in its trailer.
                # Both were cloud-only internals of ``get_status`` until now.
                "monitor_raw": status.get("monitor_raw"),
                "monitor_ts": status.get("monitor_ts"),
                "profile": status.get("profile", 0),
                # Issue #146: attached accessory from 0x75 monitor frames
                # (None on other families, which do not decode one).
                "accessory": status.get("accessory"),
                "counters": counters,
                "counters_updated_at": counters_updated_at,
                "beverages": self.beverages,
                "active_profile": published_active,
                "profiles": self._cached_profiles.get("profiles", {}),
                "beans": self._cached_beans,
                "bean_system_par": self._cached_bean_system_par,
                "lan_config": self._lan_config or {},
                "api_rate": self.api.rate_tracker.current_rate,
                "api_total_calls": self.api.rate_tracker.total_calls,
                "diagnostic": self._last_diagnostic if self.diagnostic_mode else {},
                "drink_catalog": self.drink_catalog,
                "bean_adapt": self.bean_adapt or {},
                "coffee_beans_count": len(self.coffee_beans),
            }
            # Commit the counter observation only after the full refresh has
            # built a publishable result. A failed attempt leaves it due.
            if need_full:
                self._track_baseline_masking(counters, observed_baseline_revisions)
                self._cached_counters = counters
                self._cached_counters_updated_at = counters_updated_at
                self._last_full_refresh = now
            result["baseline_masking"] = dict(self._baseline_mask_streak)
            return result
        except DeLonghiAuthError as err:
            # Drop the profile baseline so the next successful read re-establishes
            # it as a first sighting instead of comparing against a pre-outage
            # value and hijacking the HA selection (issue #78, coderabbit #79).
            self._last_d286 = None
            # HA only opens the reauth flow on ConfigEntryAuthFailed —
            # a plain UpdateFailed loops forever with last_update_success=False
            # and the user is never prompted to re-enter credentials (audit C1).
            # Text sanitized: HA logs it verbatim in its own ERROR logger,
            # outside the reach of our SanitizeFilter (audit 2026-11-05).
            raise ConfigEntryAuthFailed(f"Authentication error: {sanitize(err)}") from err
        except DeLonghiApiError as err:
            self._last_d286 = None  # re-baseline on recovery (issue #78)
            # Same: the API error text can carry the DSN-bearing Ayla URL.
            raise UpdateFailed(f"Error fetching data: {sanitize(err)}") from err
        except Exception as err:  # noqa: BLE001 — last-resort guard: coordinator must surface UpdateFailed
            self._last_d286 = None  # re-baseline on recovery (issue #78)
            _LOGGER.exception("Unexpected error during coordinator refresh")
            raise UpdateFailed(f"Unexpected error: {sanitize(err)}") from err

    # ── LAN server lifecycle ─────────────────────────────────────────────

    async def _try_start_lan(self) -> None:
        """Attempt to start the embedded LAN server (once).

        LAN failures MUST NEVER crash the integration — cloud mode remains
        the fallback. All errors are caught and logged.
        """
        self._lan_start_attempted = True
        lan = self._lan_config or {}
        if not lan.get("lan_enabled"):
            _LAN_LOGGER.debug("LAN not enabled in cloud config, skipping")
            return
        lan_key = lan.get("lanip_key")
        lan_ip = lan.get("lan_ip")
        if not lan_key or not lan_ip:
            _LAN_LOGGER.debug("LAN key or IP missing in cloud config, skipping")
            return

        local_ip = self._get_local_ip(lan_ip)
        if not local_ip:
            _LAN_LOGGER.warning("Cannot determine local IP to reach device %s, LAN server not started", lan_ip)
            return

        try:
            config = LanServerConfig(
                dsn=self.dsn,
                lan_key=lan_key,
                advertised_ip=local_ip,
                # Narrow the bind to the interface that reaches the device
                # rather than 0.0.0.0 — keeps the LAN server off unrelated
                # interfaces (VPN, docker bridges, public WAN on weird HA
                # setups).
                bind_host=local_ip,
                # Only accept inbound requests from the device itself.
                # 127.0.0.1 / ::1 stays allowed automatically for diag.
                allowed_peers=frozenset({lan_ip}),
            )
            server = DeLonghiLanServer(config, on_property=self._on_lan_property)
            await server.start()
            self._lan_server = server
            _LAN_LOGGER.info(
                "LAN server started on %s:%d, device=%s (peer allowlist enforced)",
                local_ip,
                server.port,
                lan_ip,
            )
        except Exception:  # noqa: BLE001
            _LAN_LOGGER.exception("LAN server start failed, falling back to cloud")
            return

        # Open the LAN session: POST (never PUT) triggers the module's key
        # exchange; a periodic job then keep-alives (PUT) or re-opens (POST)
        # as the session lives or dies (issue #50).
        self._lan_open_pending_since = time.monotonic()
        await self._lan_open_session()
        hass = getattr(self, "hass", None)
        if hass is not None and self._lan_session_unsub is None:
            self._lan_session_unsub = async_track_time_interval(
                hass, self._lan_session_tick, timedelta(seconds=LAN_KEEPALIVE_SECONDS)
            )

    async def _lan_open_session(self) -> None:
        """POST local_reg to open (or reopen) the module's LAN session."""
        server = self._lan_server
        lan = self._lan_config or {}
        lan_ip = lan.get("lan_ip")
        if server is None or not lan_ip:
            return
        try:
            import aiohttp

            await register_with_device(
                aiohttp.ClientSession,
                device_ip=lan_ip,
                advertised_ip=server.advertised_ip,
                advertised_port=server.port,
                method="POST",
                dsn=self.dsn,
                notify=server.has_pending,
            )
            self._lan_open_pending_since = time.monotonic()
            _LAN_LOGGER.info("LAN registration POST accepted by %s — waiting for key exchange", lan_ip)
        except LanError:
            self._lan_open_pending_since = time.monotonic()
            _LAN_LOGGER.warning("LAN registration POST failed, will retry on next tick")
        except Exception as err:  # noqa: BLE001
            self._lan_open_pending_since = time.monotonic()
            _LAN_LOGGER.warning("Unexpected error during LAN registration: %s", err)

    def _lan_monitor_recovery_due(self, server: DeLonghiLanServer) -> bool:
        """True when a controlled re-registration should try to revive
        monitor pushes (issue #148 follow-up).

        All of: session alive (command polling healthy — a dead session
        already re-opens through the stale path, a poll-stalled one
        through the poll-stall path), no monitor frame for longer than
        LAN_MONITOR_MAX_AGE_SECONDS, cloud monitor stale too (a fresh
        cloud frame means the state is known; no need to churn the
        registration), no freshly queued command to delay, and the
        backoff since the last attempt has elapsed. Normal standby
        satisfies the age conditions — the machine simply does not push
        in standby — so attempts there are bounded by the backoff, not
        eliminated.

        A queued command only vetoes while it can still be picked up:
        past LAN_PENDING_RECOVERY_BLOCK_SECONDS the module has stopped
        collecting (the frame is dropped at delivery or superseded by
        the fresh monitor request recovery queues), so it no longer
        blocks — on 2026-12-30 one uncollected 0x75 vetoed every retry
        for 5 h 52 (issue #148).

        A recovery that is otherwise due is also deferred once per
        episode when the device used the data plane within
        LAN_MONITOR_RECOVERY_DEFER_SECONDS: in the reporter's
        85-attempt table every miss overlapped a data_request echo
        POST, so the re-registration must not race activity still in
        flight (issue #148).
        """
        if server.has_pending:
            pending_age = server.pending_age()
            if pending_age is None or pending_age <= LAN_PENDING_RECOVERY_BLOCK_SECONDS:
                _LAN_LOGGER.debug(
                    "Monitor recovery skipped: command queued %s ago awaiting pickup",
                    "just now" if pending_age is None else f"{pending_age:.0f}s",
                )
                return False
        now = monotonic()
        reference = self._lan_monitor_received_at
        if reference is None:
            # No frame since startup: age from the first tick that saw a
            # live session without one, so a wedged-from-boot machine is
            # covered too.
            if self._lan_no_monitor_since is None:
                self._lan_no_monitor_since = now
            reference = self._lan_no_monitor_since
        if now - reference <= LAN_MONITOR_MAX_AGE_SECONDS:
            return False
        cloud_fresh = (
            self._last_cloud_monitor_raw is not None and now - self._monitor_last_changed <= MONITOR_STALE_TIMEOUT
        )
        if cloud_fresh:
            return False
        if now < self._lan_reregister_next_at:
            return False
        # Issue #148, 2027-01-02: this recovery is only meaningful
        # while polling is genuinely healthy. poll_age() is the real
        # data-plane clock (never handshake-seeded, never reset), so
        # a device that has not actually polled or pushed for a full
        # stale interval is in a poll stall, not in this branch's
        # case — the stall/stale paths own it. Before this check the
        # recovery fired at 09:27 claiming "polling healthy" 2,119 s
        # after the last actual GET, and queued another 0x75 onto a
        # queue the module was not draining.
        real_age = server.poll_age()
        if real_age is not None and real_age > LAN_SESSION_STALE_SECONDS:
            _LAN_LOGGER.debug(
                "Monitor recovery not due: no real command poll or push for %.0fs "
                "(poll stall, not healthy polling — issue #148)",
                real_age,
            )
            return False
        # Issue #148: every missed recovery in the reporter's 85-attempt
        # table had a data_request echo POST overlapping the warning —
        # the device used the data plane (poll or push) seconds before
        # the re-registration, and the new handshake then raced that
        # in-flight activity (first GET 18–25 ms after the handshake,
        # app_id tail in the first 0x75 echo). Defer once per episode
        # when the last poll/push is that recent; the next keep-alive
        # tick (20 s) re-evaluates with the overlap gone. The deferral
        # is logged, and the recovery warning below logs the activity
        # age it finally ran with, so a field night can tell deferred
        # attempts apart from immediate ones.
        poll_age = server.poll_age()
        if poll_age is not None and poll_age <= LAN_MONITOR_RECOVERY_DEFER_SECONDS and not self._lan_recovery_deferred:
            self._lan_recovery_deferred = True
            _LAN_LOGGER.warning(
                "Monitor recovery deferred once: device activity (command poll or push) %.1fs ago, "
                "inside the %.0fs overlap window (issue #148) — re-evaluating on the next tick",
                poll_age,
                LAN_MONITOR_RECOVERY_DEFER_SECONDS,
            )
            return False
        return True

    async def _lan_session_tick(self, _now: datetime) -> None:
        """Keep-alive / re-open loop — the module expects a nudge every ~20 s.

        State machine (mirrors the official app and cremalink's nudger):
          no session            -> POST (open; retried every tick until handshake)
          live session          -> PUT  (keep-alive, notify=pending commands)
          stale session -> reset + POST on next tick — never PUT
                                   after dropping our keys (hollow session)
        """
        server = self._lan_server
        lan = self._lan_config or {}
        lan_ip = lan.get("lan_ip")
        if server is None or not lan_ip:
            return
        try:
            import aiohttp

            if server.session is None:
                await self._lan_open_session()
            elif not server.is_session_alive(LAN_SESSION_STALE_SECONDS):
                _LAN_LOGGER.warning(
                    "LAN session stale (device silent for >%.0fs) — dropping keys, re-opening with POST on next tick",
                    LAN_SESSION_STALE_SECONDS,
                )
                server.reset_session()
                self._lan_active = False
                await self._lan_open_session()
            elif not server.is_polling_alive(LAN_SESSION_STALE_SECONDS):
                # Handshakes still complete, so is_session_alive calls
                # this session healthy — but the module has not fetched
                # the command queue or pushed data for a full stale
                # interval: the issue #148 stall signature (71
                # handshakes, zero polls, on 2026-12-30). Re-open the
                # session like the stale path; without this branch the
                # stall is invisible and the freeze lasts for hours.
                _LAN_LOGGER.warning(
                    "LAN poll stall (handshakes continue but no command poll or push for >%.0fs) — "
                    "dropping keys, re-opening with POST on next tick",
                    LAN_SESSION_STALE_SECONDS,
                )
                server.reset_session()
                self._lan_active = False
                await self._lan_open_session()
            elif self._lan_monitor_recovery_due(server):
                # Polling healthy, monitor pushes dead, cloud frozen
                # (issue #148). Field test on 1.9.20: re-registration
                # alone did NOT revive pushes (13 attempts overnight,
                # handshakes and polls healthy, zero monitor frames),
                # while a manual reload restored the state in <5 s.
                # What a reload does that re-registration did not:
                # a cloud wake (ping_connected) before the LAN session
                # restarts. And on this family ping_connected succeeds
                # (device_connected), so the keepalive path never falls
                # back to request_monitor — the explicit monitor request
                # (0x75 on millcore) was never sent at all. Recovery now
                # does all three, once, then backs off (see const.py):
                # queue the monitor request on the LAN command queue
                # (the queue survives reset_session, so the first poll
                # after the new handshake delivers it, with the
                # registration notify flag set), ping + request_monitor
                # on the cloud side unconditionally, then re-register.
                _LAN_LOGGER.warning(
                    "LAN polling healthy but no monitor push for >%.0f min and cloud monitor stale — "
                    "requesting monitor frame and re-registering to revive monitor pushes "
                    "(next attempt in %.0f min if still silent)",
                    LAN_MONITOR_MAX_AGE_SECONDS / 60,
                    self._lan_reregister_backoff / 60,
                )
                # Issue #148: record the data-plane silence this attempt
                # ran with (and whether it was the deferred retry), so
                # field logs can be matched against the overlap table.
                _poll_age = server.poll_age()
                _LAN_LOGGER.info(
                    "Monitor recovery running: last device activity (command poll or push) %s, deferred=%s (issue #148)",
                    "never" if _poll_age is None else f"{_poll_age:.1f}s ago",
                    self._lan_recovery_deferred,
                )
                self._lan_recovery_deferred = False
                if server.has_pending:
                    # _lan_monitor_recovery_due let this through: the
                    # queued frame is older than the pickup bound, so
                    # the module stopped collecting it — say so once,
                    # or the override looks like a lost command.
                    _LAN_LOGGER.warning(
                        "Monitor recovery proceeding despite a command queued for %.0fs without pickup (issue #148)",
                        server.pending_age() or 0.0,
                    )
                self._lan_reregister_next_at = monotonic() + self._lan_reregister_backoff
                self._lan_reregister_backoff = min(
                    self._lan_reregister_backoff * 2, LAN_MONITOR_REREGISTER_BACKOFF_MAX_SECONDS
                )
                try:
                    # ttl_guard (issue #148, 2027-01-02): a 0x75 queued
                    # while the module is not polling must expire like
                    # brew/cancel commands do. Without it, six monitor
                    # requests queued during one stall were still in
                    # the queue hours later and drained in order after
                    # reconnect, the oldest carrying a timestamp from
                    # 2.5 h earlier. With the TTL, a newer request
                    # effectively supersedes older uncollected ones:
                    # they are dropped at pickup, never delivered.
                    await self.send_command_lan(self.api.monitor_command(), ttl_guard=True)
                except Exception as err:  # noqa: BLE001 — recovery must still re-register
                    _LAN_LOGGER.debug("LAN monitor request queueing failed: %s", err)
                for wake in (self.api.ping_connected, self.api.request_monitor):
                    try:
                        await self.hass.async_add_executor_job(wake, self.dsn)
                    except Exception as err:  # noqa: BLE001 — best-effort cloud wake
                        _LAN_LOGGER.debug("Cloud wake during monitor recovery failed: %s", err)
                server.reset_session()
                self._lan_active = False
                await self._lan_open_session()
            else:
                await register_with_device(
                    aiohttp.ClientSession,
                    device_ip=lan_ip,
                    advertised_ip=server.advertised_ip,
                    advertised_port=server.port,
                    method="PUT",
                    notify=server.has_pending,
                )
        except Exception as err:  # noqa: BLE001 — the tick must never die
            _LAN_LOGGER.debug("LAN session tick failed: %s", err)
        # lan_active reflects reality: a real handshake, never a bare 2xx.
        self._lan_active = server.session is not None and server.is_session_alive(LAN_SESSION_STALE_SECONDS)
        if server.session is not None:
            self._lan_no_handshake_warned = False
        if (
            server.session is None
            and self._lan_open_pending_since
            and time.monotonic() - self._lan_open_pending_since > 30
            and not self._lan_no_handshake_warned
        ):
            self._lan_no_handshake_warned = True
            _LAN_LOGGER.warning(
                "No key exchange received 30 s after local_reg POST — "
                "check that no other LAN client (cremalink, Coffee Link app) "
                "holds the module's single registration slot"
            )

    def _merge_lan_bean_slots(self, cached: list[tuple[str, Any]]) -> list[dict[str, Any]] | None:
        """Merge LAN-pushed bean-slot properties into the cached bean list.

        Issue #114: ``data["beans"]`` is rebuilt only by the cloud full
        refresh (every FULL_REFRESH_INTERVAL), so a bean-slot property the
        machine pushed on the LAN socket stayed invisible on
        ``sensor.*_bean_system`` for minutes. Re-parse the pushed slots with
        the same parser and replace just those ids in ``_cached_beans`` —
        other configured profiles keep their cached values. Returns the new
        list, or ``None`` when this push carried no bean-slot property.
        """
        props = {name: {"value": value} for name, value in cached if name in BEAN_SYSTEM_PROPERTIES and value}
        if not props:
            return None
        try:
            updates = self.api.parse_bean_systems(props)
        except Exception:  # noqa: BLE001 — LAN data is an optimisation, never fatal
            _LOGGER.debug("LAN bean-slot parse skipped", exc_info=True)
            return None
        if not updates:
            return None
        current = self._cached_beans
        if not current and isinstance(getattr(self, "data", None), dict):
            current = self.data.get("beans") or []
        merged = [dict(bean) for bean in current if isinstance(bean, dict)]
        by_id = {bean.get("id"): idx for idx, bean in enumerate(merged)}
        for bean in updates:
            if not isinstance(bean, dict):
                continue
            idx = by_id.get(bean.get("id"))
            if idx is None:
                by_id[bean.get("id")] = len(merged)
                merged.append(bean)
            else:
                merged[idx] = bean
        merged.sort(key=lambda bean: bean.get("id", 0))
        self._cached_beans = merged
        return merged

    @staticmethod
    def _brewing_evidence(state: Any, progress: Any) -> bool:
        """True when a monitor snapshot shows a beverage cycle running."""
        if state in BREW_ACTIVE_STATES:
            return True
        return state == "Ready" and isinstance(progress, (int, float)) and progress > 0

    def _warn_brew_started_with_pending_command(
        self, before_state: Any, before_progress: Any, overlay: dict[str, Any]
    ) -> None:
        """Warn when brewing starts while a LAN command awaits pickup (#115).

        A command still sitting in the LAN queue has not been fetched by
        the machine, so it cannot be the cycle the monitor just started
        showing. On 2026-12-29 a short brew began 12 s before the first
        poll that fetched the queued Long Coffee — with this warning the
        next occurrence is identifiable from the log alone, without
        reconstructing poll timing by hand. Once per queued episode:
        the flag re-arms when the queue drains.
        """
        server = self._lan_server
        if server is None:
            return
        if not getattr(server, "has_pending", False):
            self._brew_pending_warned = False
            return
        if self._brew_pending_warned:
            return
        if not self._brewing_evidence(overlay.get("machine_state"), overlay.get("progress")):
            return
        if self._brewing_evidence(before_state, before_progress):
            return
        self._brew_pending_warned = True
        depth = getattr(server, "queue_depth", None)
        _LAN_LOGGER.warning(
            "Brewing started (state %s, progress %s) while a LAN command is still "
            "queued awaiting pickup (queue_depth=%s) — the cycle in progress did "
            "not come from the queued command (issue #115)",
            overlay.get("machine_state"),
            overlay.get("progress"),
            depth if isinstance(depth, int) else "unknown",
        )

    async def _on_lan_property(self, data: dict[str, Any]) -> None:
        """Callback invoked when the machine pushes a decrypted datapoint.

        Accepts the shapes seen in the wild:
          - ``{"property": {"name": ..., "value": ...}}``
          - ``{"properties": [{"property": {...}}, ...]}``
          - ``{"seq_no": N, "data": {"name": ..., "value": ...}}``
            (ECAM610.75 / DL-millcore — this is the shape in the issue #10
            logs; previously unrecognized, so all LAN telemetry was decoded
            then silently discarded.)
        """
        _LAN_LOGGER.debug("LAN property received: %s", data)

        cached: list[tuple[str, Any]] = []

        # ECAM610.75 / millcore envelope: {"seq_no": N, "data": {...}}
        inner = data.get("data")
        if isinstance(inner, dict) and inner.get("name"):
            cached.append((inner["name"], inner.get("value")))

        prop = data.get("property")
        if isinstance(prop, dict) and prop.get("name"):
            cached.append((prop["name"], prop.get("value")))

        for entry in data.get("properties") or []:
            if not isinstance(entry, dict):
                continue
            p = entry.get("property") if isinstance(entry.get("property"), dict) else entry
            if isinstance(p, dict) and p.get("name"):
                cached.append((p["name"], p.get("value")))

        # Stale command echoes (issue #115): outbound-only properties
        # coming back inbound. Drop them before anything else — do not
        # cache, do not log at INFO, and above all do not re-queue.
        if any(name in LAN_COMMAND_PROPERTIES for name, _ in cached):
            _LAN_LOGGER.debug(
                "LAN command echo ignored: %s",
                [name for name, _ in cached if name in LAN_COMMAND_PROPERTIES],
            )
            cached = [(name, value) for name, value in cached if name not in LAN_COMMAND_PROPERTIES]

        for name, value in cached:
            self._observe_brew_receipt(name, value)
            self._lan_properties[name] = value
            _LAN_LOGGER.info("LAN property: %s = %s", name, value)

        # Trigger entity update so sensors can pick up LAN data
        if self._lan_properties:
            merged = dict(self.data) if isinstance(self.data, dict) else {}
            merged["lan_properties"] = dict(self._lan_properties)
            # A monitor pushed on the socket is the freshest state there is —
            # apply it immediately instead of waiting for the next 60s cloud
            # poll, which on DL-millcore would keep showing the frozen value
            # (issue #50: power-on via HA left the machine "Off" until the
            # Coffee Link app was opened).
            # Stamp the frame's arrival (issue #148) — only a parseable
            # monitor datapoint counts, and only this stamp may age it.
            for name, value in cached:
                if name in LAN_MONITOR_PROPERTIES and value:
                    try:
                        if self.api.parse_monitor_value(value):
                            self._lan_monitor_received_at = monotonic()
                    except Exception:  # noqa: BLE001 — diagnostics must not break pushes
                        pass
            pushed_monitor = any(name in LAN_MONITOR_PROPERTIES for name, _ in cached)
            if pushed_monitor:
                before = merged.get("machine_state")
                before_progress = merged.get("monitor_progress")
                overlay = self._lan_monitor_status()
                if overlay:
                    # Only a newly pushed, valid frame can advance this clock;
                    # a stale cached frame reused by the overlay cannot.
                    try:
                        if any(
                            name in LAN_MONITOR_PROPERTIES and value and self.api.parse_monitor_value(value) == overlay
                            for name, value in cached
                        ):
                            self.last_lan_monitor_utc = datetime.now(UTC).isoformat()
                    except Exception:  # noqa: BLE001 — diagnostics must not affect monitor handling
                        _LOGGER.debug("LAN monitor timestamp skipped", exc_info=True)
                    merged = self._apply_lan_monitor_to_data(merged, overlay)
                    # A socket push is the freshest LAN evidence — it becomes
                    # the sticky overlay, so a later poll whose session went
                    # stale keeps this state instead of flickering back to
                    # the frozen cloud value (issue #50).
                    self._lan_sticky = overlay
                    self._lan_sticky_at = self._lan_monitor_received_at or monotonic()
                    self._lan_sticky_cloud_raw = self._last_cloud_monitor_raw
                    # A real monitor push ends any #148 recovery episode:
                    # re-arm the re-registration backoff for the next one.
                    # The cloud staleness clock (_last_monitor_raw /
                    # _monitor_last_changed) is deliberately NOT touched —
                    # it ages the cloud source only, and resetting it here
                    # is what let a frozen cloud frame look fresh for a
                    # second 45 min after the overlay expired.
                    self._lan_no_monitor_since = None
                    self._lan_reregister_next_at = 0.0
                    self._lan_reregister_backoff = LAN_MONITOR_REREGISTER_BACKOFF_INITIAL_SECONDS
                    self._lan_recovery_deferred = False
                    if merged.get("machine_state") != before:
                        _LAN_LOGGER.info("LAN monitor: machine state %s → %s", before, merged.get("machine_state"))
                    self._warn_brew_started_with_pending_command(before, before_progress, overlay)
                    # Keep the automatic target in sync with the LAN-published
                    # monitor so resolve() and the published observation agree
                    # (numanx11 #79 r3). Explicit choice wins; a cloud/monitor
                    # conflict asks. The cloud baseline (_last_d286) is left
                    # alone — a LAN monitor byte is not a cloud transition.
                    if self.selected_profile is None:
                        self._auto_profile = _auto_target_from(merged.get("active_profile"), merged.get("profile"))
            # Issue #114: a pushed bean-slot property is fresher than the
            # cached ``beans`` list (cloud full refresh only) — apply it now.
            bean_updates = self._merge_lan_bean_slots(cached)
            if bean_updates is not None:
                merged["beans"] = bean_updates
            self.async_set_updated_data(merged)
        else:
            self.async_set_updated_data(self.data if self.data else {})

    def lan_session_alive(self) -> bool:
        """True when a LAN server is running and its session is fresh.

        Issue #47 (review finding 4): the power switch asks this before
        arming its confirmation ladder — a frozen cloud monitor is bearable
        while a live LAN session still pushes fresh frames, but with neither
        witness the ladder could never confirm and must not run at all.
        """
        server = self._lan_server
        if server is None:
            return False
        try:
            return bool(server.is_session_alive(LAN_SESSION_STALE_SECONDS))
        except Exception:  # noqa: BLE001 — a probe must never raise into the switch
            _LOGGER.debug("lan_session_alive probe failed", exc_info=True)
            return False

    async def async_select_bean_f0_lan(self, bean_index: int) -> None:
        """Queue exactly the unsigned F0 capture over LAN; never cloud-fallback.

        Success here means queued, not applied. No companion 0x90 command is
        guessed from the structural-only history in #109.
        """
        if self.api._oem_model != "DL-millcore" or self.api._cmd_property != "data_request":  # noqa: SLF001
            raise DeLonghiApiError("Experimental F0 selection requires DL-millcore with data_request")
        command = self.api.build_bean_select_f0(bean_index)
        if not await self.send_command_lan(command, shape=False):
            raise DeLonghiApiError("Experimental F0 selection requires an active LAN session; no cloud command sent")
        _LAN_LOGGER.info("Experimental bean F0 index %d queued on LAN; application is not confirmed", bean_index)

    async def send_command_lan(
        self,
        ecam_bytes: bytes,
        *,
        return_fetch_event: bool = False,
        brew: bool = False,
        shape: bool | None = None,
        retry_guard: Callable[[], bool] | None = None,
        ttl_guard: bool = False,
    ) -> bool | asyncio.Event:
        """Enqueue an ECAM command for delivery on the next device LAN poll.

        Returns True when the LAN session is active and the command was
        queued. Returns False when the LAN path is unavailable — the caller
        is expected to fall back to the cloud ``send_command``.

        Packet shape matches what the device already receives over Ayla:
        a base64-encoded ECAM command + timestamp (± app_id), wrapped in
        the Ayla ``properties[].property`` envelope. An explicit ``shape``
        also selects a single packet shape for non-brew diagnostic commands;
        None retains the existing compatibility pair for data_request.

        With ``ttl_guard`` the non-brew branches queue a
        ``QueuedCommandReceipt`` instead of a bare event, so the #148
        queue TTL drops the command if the module never picks it up.
        Brews carry their own receipt and ignore the flag.
        """
        server = self._lan_server
        if server is None or server.session is None:
            return False
        if not server.is_session_alive(LAN_SESSION_STALE_SECONDS):
            _LAN_LOGGER.warning(
                "LAN session stale (device silent for >%.0fs), falling back to cloud",
                LAN_SESSION_STALE_SECONDS,
            )
            return False

        if self._active_shape_receipt is not None and retry_guard is None:
            self._active_shape_receipt.ambiguous = True
        include_app_id = (self.api._cmd_property != "data_request") if shape is None else shape  # noqa: SLF001
        property_name = self.api._cmd_property or "app_data_request"  # noqa: SLF001

        # A brew is non-idempotent: some firmware executes both shapes.
        # Infer the brew opcode as a safety net for callers that omit the
        # explicit flag. Other commands retain the compatibility pair used
        # since #10/#34.
        is_brew_command = len(ecam_bytes) >= 4 and ecam_bytes[0] == 0x0D and ecam_bytes[2:4] == b"\x83\xf0"
        if self.api._cmd_property == "data_request" and (brew or is_brew_command):  # noqa: SLF001
            selected = self._lan_brew_shape if shape is None else shape
            receipt = BrewReceipt(selected, self._snapshot_brew_receipt, retry_guard)
            b64 = self.api._build_packet(ecam_bytes, include_app_id=selected)  # noqa: SLF001
            payload = {
                "properties": [
                    {"property": {"base_type": "string", "dsn": self.dsn, "name": property_name, "value": b64}}
                ]
            }
            await server.enqueue_command(payload, fetched=receipt)
            return receipt if return_fetch_event else True

        if self.api._cmd_property == "data_request" and shape is None:  # noqa: SLF001
            props = []
            for app_id_flag in (False, True):
                b64 = self.api._build_packet(ecam_bytes, include_app_id=app_id_flag)  # noqa: SLF001
                props.append(
                    {
                        "property": {
                            "base_type": "string",
                            "dsn": self.dsn,
                            "name": property_name,
                            "value": b64,
                        }
                    }
                )
            payload = {"properties": props}
            fetched = await server.enqueue_command(payload, fetched=QueuedCommandReceipt() if ttl_guard else None)
            _LAN_LOGGER.info(
                "LAN command queued (both shapes): property=%s ecam=%s",
                property_name,
                ecam_bytes.hex(),
            )
            return fetched if return_fetch_event else True

        b64 = self.api._build_packet(ecam_bytes, include_app_id=include_app_id)  # noqa: SLF001

        payload = {
            "properties": [
                {
                    "property": {
                        "base_type": "string",
                        "dsn": self.dsn,
                        "name": property_name,
                        "value": b64,
                    }
                }
            ]
        }
        fetched = await server.enqueue_command(payload, fetched=QueuedCommandReceipt() if ttl_guard else None)
        _LAN_LOGGER.info(
            "LAN command queued: property=%s ecam=%s (app_id=%s)",
            property_name,
            ecam_bytes.hex(),
            include_app_id,
        )
        return fetched if return_fetch_event else True

    @staticmethod
    def _get_local_ip(device_ip: str) -> str | None:
        """Determine the local IP that can reach *device_ip*.

        Opens a UDP socket toward the device (never actually sends) and
        reads back the source address the OS chose — this is the correct
        interface on multi-homed hosts.
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((device_ip, 80))
                return sock.getsockname()[0]
        except OSError:
            return None

    async def async_stop_lan(self) -> None:
        """Cleanly stop the LAN server (called from async_unload_entry)."""
        if self._lan_session_unsub is not None:
            self._lan_session_unsub()
            self._lan_session_unsub = None
        if self._lan_server is not None:
            try:
                await self._lan_server.stop()
            except Exception:  # noqa: BLE001
                _LAN_LOGGER.exception("Error stopping LAN server")
            self._lan_server = None
            self._lan_active = False
            # lan.py already logs "LAN server stopped" — the duplicate here
            # made testers hunt for a phantom port war (issue #50 audit).

    async def _load_contentstack(self) -> None:
        """Load drink catalog and bean adapt from ContentStack CMS (once).

        ContentStack prod_drink titles follow the pattern:
        "{DrinkName} {ECAM_MODEL} {SKU} {FW_VERSION}"
        e.g. "Espresso ECAM63050 0132250181 1.1-1.0-2.5"

        A full enumeration of the catalog (2026-04-09) returned only
        ECAM47 and ECAM63 families. Machines in other families
        (PrimaDonna Soul ECAM61, Dinamica Plus ECAM37, …) still get a
        lookup attempt so future data updates are picked up automatically,
        but the contentstack module itself skips the HTTP fetch for
        families it knows are not indexed. See issue #6.
        """
        import re

        model_pattern = self._detect_contentstack_pattern()
        if not model_pattern:
            _LOGGER.debug(
                "ContentStack: cannot determine ECAM model (oem=%s, serial=%s), skipping",
                self.api._oem_model or "?",
                (self._last_all_props.get("d270_serialnumber", {}) or {}).get("value", "?"),
            )
            self._contentstack_loaded = True
            return

        # Derive a model_name hint from TranscodeTable for cases where the
        # dotted variant ("ECAM610.75") might one day appear in title data.
        model_name = ""
        if self.api.model_info:
            raw_name = self.api.model_info.get("name", "")
            if isinstance(raw_name, str):
                compact = re.sub(r"[^A-Za-z0-9]", "", raw_name.replace(".", ""))
                m = re.search(r"ECAM\d+", compact, re.IGNORECASE)
                if m:
                    model_name = m.group(0)

        try:
            self.drink_catalog = await self.hass.async_add_executor_job(fetch_drink_catalog, model_pattern, model_name)
            self.bean_adapt = await self.hass.async_add_executor_job(fetch_bean_adapt, model_pattern, model_name)
            self.coffee_beans = await self.hass.async_add_executor_job(fetch_coffee_beans)
            self._contentstack_loaded = True
            if self._cs_failures:
                _LOGGER.info(
                    "ContentStack recovered after %d failed attempt(s): %d drinks, bean_adapt=%s, %d coffee beans",
                    self._cs_failures,
                    len(self.drink_catalog),
                    bool(self.bean_adapt),
                    len(self.coffee_beans),
                )
                self._cs_failures = 0
                self._cs_next_retry = 0.0
            else:
                _LOGGER.info(
                    "ContentStack loaded: %d drinks, bean_adapt=%s, %d coffee beans",
                    len(self.drink_catalog),
                    bool(self.bean_adapt),
                    len(self.coffee_beans),
                )
        except Exception:  # noqa: BLE001 — CMS failures must not block refresh
            # Exponential backoff: the catalog is auxiliary (brews run off the
            # machine's own recipes), so an unreachable CMS — DNS filter, offline
            # uplink — must not produce a full traceback every 10 minutes.
            # First failure keeps the traceback for diagnostics; after that,
            # single-line warnings as the retry window doubles toward the ceiling.
            self._cs_failures += 1
            backoff = min(FULL_REFRESH_INTERVAL * 2**self._cs_failures, CONTENTSTACK_RETRY_MAX)
            self._cs_next_retry = monotonic() + backoff
            if self._cs_failures == 1:
                _LOGGER.exception(
                    "ContentStack load failed (network/DNS to eu-cdn.contentstack.com?), next retry in ~%d min",
                    backoff // 60,
                )
            else:
                _LOGGER.warning(
                    "ContentStack still unavailable (attempt %d), next retry in ~%d min",
                    self._cs_failures,
                    backoff // 60,
                )

    def _detect_contentstack_pattern(self) -> str:
        """Return the best ECAM pattern for ContentStack title lookups.

        Order of precedence:
        1. ``d270_serialnumber`` raw — plaintext serials like ``ECAM61075MB…``.
        2. ``d270_serialnumber`` decoded — binary envelope SKU (issue #10).
        3. TranscodeTable model info (``appModelId``/``product_code``/``name``).
        4. Static OEM → ECAM family map (covers firmwares that surface no
           identifying string anywhere else, e.g. PD Soul ``DL-millcore``).

        Returning a non-empty pattern does not imply ContentStack actually
        indexes that family — only ECAM47/ECAM63 are populated as of
        2026-04. The downstream :func:`fetch_drink_catalog` path skips the
        HTTP call for unindexed families. Surfacing the correct family
        anyway lets users see their machine recognised in logs and gives
        future ContentStack data updates a working hook.
        """
        import re

        from .api import DeLonghiApi
        from .const import SKU_TO_ECAM_PATTERN

        if self._last_all_props:
            serial_prop = self._last_all_props.get("d270_serialnumber", {})
            serial_val = serial_prop.get("value", "") if isinstance(serial_prop, dict) else ""
            if serial_val:
                match = re.search(r"ECAM\d+", serial_val, re.IGNORECASE)
                if match:
                    return match.group(0).upper()
                # Binary envelope (PR #19) — decode and try a SKU-based map.
                serial_info = DeLonghiApi.parse_serial_number(serial_val)
                if serial_info and serial_info.get("format") == "binary":
                    sku = serial_info.get("sku", "")
                    if sku and sku in SKU_TO_ECAM_PATTERN:
                        return SKU_TO_ECAM_PATTERN[sku]

        if self.api.model_info:
            info = self.api.model_info
            for field in ("appModelId", "product_code", "name"):
                value = info.get(field, "")
                if isinstance(value, str):
                    # Drop punctuation so "ECAM610.75" collapses to "ECAM61075".
                    cleaned = value.replace(".", "")
                    match = re.search(r"ECAM\d+", cleaned, re.IGNORECASE)
                    if match:
                        return match.group(0).upper()

        oem = self.api._oem_model or ""
        # Map covers OEM identifiers we have hardware for. Families that
        # ContentStack does not yet index (ECAM61 PD Soul) are still listed
        # so the integration can surface the correct family in logs;
        # contentstack.fetch_drink_catalog short-circuits unknown families.
        oem_ecam_map = {
            "DL-striker-cb": "ECAM63050",
            "DL-striker-best": "ECAM63075",
            "DL-pd-soul": "ECAM61075",
            "DL-pd-soul-better": "ECAM61075",
            "DL-millcore": "ECAM61075",
        }
        return oem_ecam_map.get(oem, "")
