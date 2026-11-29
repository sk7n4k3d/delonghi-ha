"""Test DeLonghiPowerSwitch — retry task lifecycle + power flow + state inference."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.delonghi_coffee import switch as switch_mod  # noqa: E402
from custom_components.delonghi_coffee.api import DeLonghiApiError  # noqa: E402
from custom_components.delonghi_coffee.const import (  # noqa: E402
    POWER_CONFIRM_POLL,
    POWER_CONFIRM_WINDOWS,
    POWER_ON_RETRIES,
)
from custom_components.delonghi_coffee.switch import DeLonghiPowerSwitch  # noqa: E402

# Total 1 s reads the confirmation ladder performs before its safety-net sleep
# (one window per send, mirrors the implementation).
LADDER_TICKS = sum(int(w / POWER_CONFIRM_POLL) for w in POWER_CONFIRM_WINDOWS)


def _make_switch() -> DeLonghiPowerSwitch:
    """Construct a switch with stubbed HA internals."""
    api = MagicMock()
    coordinator = MagicMock()
    coordinator.data = {"machine_state": "Off"}
    coordinator.async_request_refresh = AsyncMock()
    coordinator.request_fast_poll = MagicMock()
    # LAN path unavailable by default — switch falls back to cloud send_command,
    # which is what the existing tests assert on.
    coordinator.send_command_lan = AsyncMock(return_value=False)
    return DeLonghiPowerSwitch(
        api=api,
        coordinator=coordinator,
        dsn="DSN-TEST",
        model="DL-striker-cb",
        device_name="Test Machine",
        sw_version="1.0",
    )


class TestRetryTaskLifecycle:
    """Regression tests for F6 — orphan task cleanup on entity removal."""

    def test_retry_task_field_initialised(self):
        """__init__ exposes a _retry_task slot defaulting to None."""
        sw = _make_switch()
        assert sw._retry_task is None

    def test_retry_task_cancelled_on_removal(self):
        """async_will_remove_from_hass cancels the pending retry task."""

        async def _scenario() -> None:
            sw = _make_switch()

            async def _never() -> None:
                await asyncio.sleep(3600)

            sw._retry_task = asyncio.create_task(_never())
            # Give the event loop a tick to schedule the task.
            await asyncio.sleep(0)
            assert not sw._retry_task.done()

            await sw.async_will_remove_from_hass()

            # Slot cleared after teardown.
            assert sw._retry_task is None

        asyncio.run(_scenario())

    def test_removal_is_noop_when_no_task(self):
        """Removing an entity that never launched a retry is safe."""

        async def _scenario() -> None:
            sw = _make_switch()
            await sw.async_will_remove_from_hass()
            assert sw._retry_task is None

        asyncio.run(_scenario())

    def test_removal_ignores_already_completed_task(self):
        """A retry task that finished normally is cleaned up without error."""

        async def _scenario() -> None:
            sw = _make_switch()

            async def _done() -> None:
                return

            sw._retry_task = asyncio.create_task(_done())
            await sw._retry_task  # wait for completion
            await sw.async_will_remove_from_hass()
            assert sw._retry_task is None

        asyncio.run(_scenario())


def _make_hass():
    """Hass with awaitable executor + sync task scheduler."""
    hass = MagicMock()

    async def _run_executor(func, *args, **kwargs):
        return func(*args, **kwargs)

    hass.async_add_executor_job = _run_executor

    def _create_task(coro, *args, **kwargs):
        loop = asyncio.get_event_loop()
        return loop.create_task(coro)

    hass.async_create_task = _create_task
    # async_create_background_task accepts a `name` kwarg in HA core; the tests
    # only need the task scheduler semantics so we route both to the same stub.
    hass.async_create_background_task = _create_task
    return hass


class TestAssumedAndIsOn:
    def test_assumed_state_always_true(self):
        sw = _make_switch()
        assert sw.assumed_state is True

    def test_is_on_unknown_state_uses_assumed(self):
        sw = _make_switch()
        sw.coordinator.data = {"machine_state": "Unknown"}
        sw._assumed_on = True
        assert sw.is_on is True
        sw._assumed_on = False
        assert sw.is_on is False

    def test_is_on_off_state_returns_false(self):
        sw = _make_switch()
        sw.coordinator.data = {"machine_state": "Off"}
        assert sw.is_on is False

    def test_is_on_going_to_sleep_returns_false(self):
        sw = _make_switch()
        sw.coordinator.data = {"machine_state": "Going to sleep"}
        assert sw.is_on is False

    def test_is_on_brewing_returns_true(self):
        sw = _make_switch()
        sw.coordinator.data = {"machine_state": "Brewing"}
        assert sw.is_on is True

    def test_is_on_ready_returns_true(self):
        sw = _make_switch()
        sw.coordinator.data = {"machine_state": "Ready"}
        assert sw.is_on is True

    def test_monitor_confirms_command_clears_assumed(self):
        sw = _make_switch()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Ready"}
        assert sw.is_on is True
        # Once the monitor confirms, _last_commanded_on is cleared
        assert sw._last_commanded_on is None
        assert sw._monitor_stale_count == 0

    def test_stale_monitor_falls_back_to_assumed(self):
        """3+ consecutive contradictions from monitor → trust assumed state.

        A "tick" is one coordinator refresh: HA invokes
        ``_handle_coordinator_update`` once per refresh and the staleness
        machine should advance exactly once. ``is_on`` is a *property* and
        can be read many times by HA (state-class evaluation, automations,
        renderers) — those repeated reads must NOT advance the counter.
        """
        sw = _make_switch()
        sw._assumed_on = True
        sw._last_commanded_on = True
        # Monitor keeps saying Off — contradicts our command
        sw.coordinator.data = {"machine_state": "Off"}
        # Tick 1: contradiction starts
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 1
        # Tick 2
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 2
        # Tick 3: stale threshold reached, assumed state takes over
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 3
        assert sw.is_on is True  # assumed_on=True wins

    def test_monitor_state_change_resets_stale_count(self):
        """If monitor state changes, the stale counter resets."""
        sw = _make_switch()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Off"}
        sw._handle_coordinator_update()  # tick 1, count=1
        sw.coordinator.data = {"machine_state": "Going to sleep"}
        sw._handle_coordinator_update()  # state changed, count resets to 1
        assert sw._monitor_stale_count == 1


class TestIsOnIdempotency:
    """B1 regression: reading the ``is_on`` property must not mutate state.

    HA reads ``is_on`` multiple times per coordinator refresh (renderers,
    state-class evaluation, automations referencing the entity). Before
    this fix, each read advanced ``_monitor_stale_count`` and could clear
    ``_last_commanded_on`` prematurely, breaking the staleness machine.
    """

    def test_is_on_property_does_not_advance_stale_counter(self):
        """Multiple is_on reads in a single update cycle must keep count stable."""
        sw = _make_switch()
        sw._assumed_on = True
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Off"}
        # Simulate one HA refresh cycle
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 1
        # HA renders the entity 5 times — none must advance the counter
        for _ in range(5):
            _ = sw.is_on
        assert sw._monitor_stale_count == 1, "is_on read mutated _monitor_stale_count — should be a pure read"

    def test_is_on_does_not_clear_last_commanded_on_on_repeated_reads(self):
        """Once the monitor confirms the command, repeated reads must not
        re-trigger the confirm log path nor reset state spuriously."""
        sw = _make_switch()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Ready"}
        sw._handle_coordinator_update()
        # First update clears the commanded flag
        assert sw._last_commanded_on is None
        # Setting it back must not be re-cleared by reads alone — only by a
        # subsequent _handle_coordinator_update with a confirming state.
        sw._last_commanded_on = True
        for _ in range(3):
            _ = sw.is_on
        assert sw._last_commanded_on is True

    def test_handle_coordinator_update_advances_state_machine(self):
        """The state machine advances once per coordinator refresh."""
        sw = _make_switch()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Off"}
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 1
        sw._handle_coordinator_update()
        assert sw._monitor_stale_count == 2

    def test_is_on_triggers_reconcile_when_data_changes_outside_handle(self):
        """If coordinator.data is replaced without _handle_coordinator_update
        (e.g. test fixtures), the next is_on read still produces the right
        answer for the new state — backstop for anything bypassing the hook.
        """
        sw = _make_switch()
        sw._last_commanded_on = None
        sw.coordinator.data = {"machine_state": "Ready"}
        assert sw.is_on is True
        # Swap the data dict identity — is_on must reflect the new state.
        sw.coordinator.data = {"machine_state": "Off"}
        assert sw.is_on is False

    def test_no_command_pending_assumed_tracks_monitor(self):
        sw = _make_switch()
        sw._last_commanded_on = None
        sw.coordinator.data = {"machine_state": "Ready"}
        assert sw.is_on is True
        assert sw._assumed_on is True


class TestAsyncTurnOnFlow:
    """Power on flow with sleep patched to no-op."""

    def test_full_sequence_on_success(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()
            # Cancel the bg retry to avoid leak
            if sw._retry_task is not None:
                sw._retry_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sw._retry_task

        asyncio.run(_go())
        sw._api.send_command.assert_called_once()
        # Issue #47: turn_on no longer claims success. ``_assumed_on`` stays
        # False until the confirmation ladder sees the machine answer, and the
        # ladder is what the background task in ``_retry_task`` now is.
        assert sw._assumed_on is False
        assert sw._last_commanded_on is True
        assert sw._retry_task is not None

    def test_concurrent_call_skipped_when_locked(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.send_command = MagicMock()

        async def _go():
            await sw._cmd_lock.acquire()
            try:
                await sw.async_turn_on()
            finally:
                sw._cmd_lock.release()

        asyncio.run(_go())
        sw._api.send_command.assert_not_called()

    def test_send_command_failure_raises(self):
        from homeassistant.exceptions import HomeAssistantError

        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock(side_effect=DeLonghiApiError("boom"))

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()

        with pytest.raises(HomeAssistantError, match="Failed to power on"):
            asyncio.run(_go())

    def test_ping_failure_falls_back_to_request_monitor(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=False)
        sw._api.request_monitor = MagicMock()
        sw._api.send_command = MagicMock()

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()
            if sw._retry_task is not None:
                sw._retry_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sw._retry_task

        asyncio.run(_go())
        # Wake phase + post-command phase both fall back to request_monitor
        assert sw._api.request_monitor.call_count >= 1
        sw._api.send_command.assert_called_once()


class TestAsyncTurnOffFlow:
    def test_off_command_succeeds(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        asyncio.run(sw.async_turn_off())

        sw._api.send_command.assert_called_once()
        assert sw._assumed_on is False
        assert sw._last_commanded_on is False

    def test_off_signals_cancel_and_waits_when_lock_held(self):
        """H-logic-2 follow-up: turn_off no longer silently skips when the
        lock is already held. It sets the cancel event (so any in-flight
        wake aborts) and then awaits the lock to send POWER_OFF.

        Earlier behaviour silently dropped the off command — confusing UX.
        """
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        async def _go():
            await sw._cmd_lock.acquire()
            # Schedule turn_off; it will set the cancel event immediately,
            # then park on lock.acquire(). We release shortly after.
            off_task = asyncio.create_task(sw.async_turn_off())
            await asyncio.sleep(0)
            assert sw._cancel_turn_on.is_set(), "turn_off must set the cancel event before parking on the lock"
            sw._cmd_lock.release()
            await asyncio.wait_for(off_task, timeout=2)

        asyncio.run(_go())
        # POWER_OFF was sent once the lock was free.
        sw._api.send_command.assert_called_once()
        from custom_components.delonghi_coffee.const import POWER_OFF_CMD

        called_off = any(POWER_OFF_CMD in args for _, args, _ in sw._api.send_command.mock_calls)
        assert called_off

    def test_off_send_command_failure_raises(self):
        from homeassistant.exceptions import HomeAssistantError

        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.send_command = MagicMock(side_effect=DeLonghiApiError("boom"))

        with pytest.raises(HomeAssistantError, match="Failed to power off"):
            asyncio.run(sw.async_turn_off())

    def test_turn_off_cancels_pending_power_on_retry(self):
        """Regression: a pending _retry_task from turn_on must be cancelled by
        turn_off, otherwise the retry rallumes the machine 3 min after the user
        explicitly asked to switch it off (observed at ~11:21 on 2026-05-01)."""
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        async def _go():
            # Simulate a pending retry from a previous turn_on
            async def _never():
                await asyncio.sleep(99999)

            sw._retry_task = asyncio.create_task(_never())
            await asyncio.sleep(0)  # let the task start
            assert not sw._retry_task.done()

            await sw.async_turn_off()

            # Yield to let the cancellation propagate to the awaited coroutine
            with contextlib.suppress(asyncio.CancelledError):
                await sw._retry_task

            # The pending retry MUST be cancelled by turn_off
            assert sw._retry_task.cancelled()

        asyncio.run(_go())

    def test_turn_off_aborts_in_progress_turn_on_wake(self):
        """H-logic-2: a turn_off issued during turn_on's wake delay must abort
        the wake and proceed to send POWER_OFF.

        Before this fix, both turn_on and turn_off shared a single
        ``_cmd_lock``: turn_on held it for ~15 s during the wake delay, and
        turn_off would observe ``_cmd_lock.locked() → True`` and return
        silently with the warning ``Power command already in progress``. The
        machine warmed up uselessly, and the 3-min retry then re-fired
        POWER_ON. UX bug observed in real life: "oops, off" within 15 s of
        "on" was silently ignored.
        """
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        async def _go():
            # Schedule turn_on; it will reach the cancellable wake-delay
            # (asyncio.wait_for on the cancel event with a long timeout)
            # within microseconds — the executor stubs make ping_connected
            # synchronous.
            on_task = asyncio.create_task(sw.async_turn_on())
            # Yield enough times to let turn_on enter its wait_for park.
            for _ in range(5):
                await asyncio.sleep(0)
            # Now issue turn_off — it must set the cancel event, unblock
            # turn_on so it returns early, then acquire the lock and send
            # POWER_OFF.
            await asyncio.wait_for(sw.async_turn_off(), timeout=2)
            # Let turn_on finish (it should have aborted before sending POWER_ON)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(on_task, timeout=2)

            # Cleanup any pending retry
            if sw._retry_task is not None:
                sw._retry_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sw._retry_task

        asyncio.run(_go())

        # POWER_OFF must have been sent (the user's intent prevailed).
        # In current buggy code, turn_off short-circuits → send_command is
        # called once for POWER_ON only. Fix sends POWER_OFF.
        from custom_components.delonghi_coffee.const import POWER_OFF_CMD

        sent_off = any(POWER_OFF_CMD in args for _, args, _ in sw._api.send_command.mock_calls)
        assert sent_off, f"async_turn_off was silently ignored. send_command calls: {sw._api.send_command.mock_calls}"
        assert sw._last_commanded_on is False

    def test_turn_off_handles_no_pending_retry(self):
        """turn_off without a prior turn_on (no _retry_task) must not crash."""
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        # No retry task pending
        assert sw._retry_task is None
        asyncio.run(sw.async_turn_off())
        # Still no retry task, command sent
        assert sw._retry_task is None
        sw._api.send_command.assert_called_once()


class TestAsyncSetupEntry:
    def test_adds_one_switch_entity(self):
        hass = MagicMock()
        entry = MagicMock()
        entry.entry_id = "eid"
        coord = MagicMock()
        coord.data = {"machine_state": "Off"}
        hass.data = {
            "delonghi_coffee": {
                entry.entry_id: {
                    "api": MagicMock(),
                    "coordinator": coord,
                    "dsn": "DSN",
                    "model": "ECAM",
                    "device_name": "Test",
                    "sw_version": "1.0",
                }
            }
        }
        added: list = []
        async_add = MagicMock(side_effect=lambda ents: added.extend(ents))
        asyncio.run(switch_mod.async_setup_entry(hass, entry, async_add))
        assert len(added) == 1
        assert isinstance(added[0], DeLonghiPowerSwitch)


async def _noop_sleep(*_args, **_kwargs):
    return None


class TestConfirmPowerOn:
    """Cover the ``_confirm_power_on`` ladder — re-send, abort and safety-net paths.

    Renamed from ``TestRetryPowerOn`` for issue #47: the blind "sleep 180 s and
    re-send once" became a confirmation ladder, so the old "1 re-send after
    180 s" expectation is now "one re-send per ``POWER_CONFIRM_WINDOWS`` entry
    (sends at t=0/20/45/75 s), then the legacy 180 s safety net". The
    2026-05-01 regression these tests
    guard (re-illuminating a machine the user had just switched off) is
    unchanged and still covered by ``test_aborts_after_user_turned_off``.

    What is left here is the lifecycle that predates #47 (user aborts, monitor
    already agreeing, transport errors, request_monitor fallback). The
    confirmation semantics themselves — which evidence counts, what a failure
    means per model family — live in ``tests/test_power_confirm.py``.
    """

    def test_confirmation_skipped_when_machine_confirms_on(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()
        sw.coordinator.data = {"machine_state": "Ready"}

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw._confirm_power_on()

        asyncio.run(_go())
        # Nothing to confirm: the staleness machine already cleared
        # _last_commanded_on when the monitor agreed with the command.
        sw._api.send_command.assert_not_called()

    def test_resends_once_per_window_then_safety_net_when_machine_still_off(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()
        sw._last_commanded_on = True
        sw._power_ping_wall = 1_700_000_000.0
        sw._power_baseline_raw = "d00ca4f001020000000700000000"
        sw.coordinator.data = {"machine_state": "Off", "monitor_raw": "d00ca4f001020000000700000000"}

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw._confirm_power_on()

        asyncio.run(_go())
        # POWER_ON_RETRIES ladder re-sends + 1 safety-net send.
        assert sw._api.send_command.call_count == POWER_ON_RETRIES + 1
        # 1 ping per ladder re-send + pre/post pair in the safety net.
        assert sw._api.ping_connected.call_count == POWER_ON_RETRIES + 2

    def test_falls_back_to_request_monitor(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(return_value=False)
        sw._api.request_monitor = MagicMock()
        sw._api.send_command = MagicMock()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Going to sleep"}

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw._confirm_power_on()

        asyncio.run(_go())
        assert sw._api.request_monitor.call_count >= 1

    def test_swallows_api_error(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(side_effect=DeLonghiApiError("boom"))
        sw._api.send_command = MagicMock()
        sw._last_commanded_on = True
        sw.coordinator.data = {"machine_state": "Off"}

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                # Must NOT raise — error is logged + swallowed
                await sw._confirm_power_on()

        asyncio.run(_go())

    def test_aborts_after_user_turned_off(self):
        """Regression: if the user issued a turn_off after the original turn_on,
        the ladder must NOT renvoie POWER_ON_CMD even if state == Off — that's
        what the user explicitly asked for. Before the fix, the retry re-allumait
        the machine 3 min after a turn_off, ignoring user intent."""
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()
        # Simulate: user did turn_on (sets last_commanded_on=True), then turn_off
        # which should set last_commanded_on=False before the retry fires.
        sw._last_commanded_on = False
        sw.coordinator.data = {"machine_state": "Off"}

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw._confirm_power_on()

        asyncio.run(_go())
        # No POWER_ON_CMD must have been sent
        sw._api.send_command.assert_not_called()
        # ping not called either
        sw._api.ping_connected.assert_not_called()

    def test_safety_net_skipped_when_monitor_settled_on(self):
        """The 180 s net re-reads the monitor: a machine that woke up in the
        meantime must not get a fourth POWER_ON."""
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()
        sw._last_commanded_on = True
        sw._power_baseline_raw = "d00ca4f001020000000700000000"
        sw.coordinator.data = {"machine_state": "Off", "monitor_raw": "d00ca4f001020000000700000000"}

        ticks = {"n": 0}

        async def _wake_after_ladder(*_args, **_kwargs):
            ticks["n"] += 1
            # Last ladder tick was LADDER_TICKS; this one is the net's sleep.
            if ticks["n"] == LADDER_TICKS + 1:
                sw.coordinator.data = {
                    "machine_state": "Ready",
                    "monitor_raw": "d00ca4f001020000000700000001",
                }

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_wake_after_ladder):
                await sw._confirm_power_on()

        asyncio.run(_go())
        # One ladder re-send per window, no safety-net send: the monitor woke
        # up first.
        assert sw._api.send_command.call_count == POWER_ON_RETRIES


class TestPowerOnExceptionPaths:
    def test_wake_failure_continues_to_send_command(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(side_effect=DeLonghiApiError("wake fail"))
        sw._api.send_command = MagicMock()

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()
            if sw._retry_task is not None:
                sw._retry_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sw._retry_task

        asyncio.run(_go())
        sw._api.send_command.assert_called_once()

    def test_post_command_ping_failure_is_swallowed(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        # Wake ping OK, but post-command ping fails
        sw._api.ping_connected = MagicMock(side_effect=[True, DeLonghiApiError("post")])
        sw._api.send_command = MagicMock()

        async def _go():
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()
            if sw._retry_task is not None:
                sw._retry_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sw._retry_task

        asyncio.run(_go())
        # Still completes successfully — the command went out, but issue #47
        # means the switch is not flipped until the monitor confirms.
        assert sw._api.send_command.call_count == 1
        assert sw._assumed_on is False

    def test_existing_retry_task_cancelled_before_new_one(self):
        """Phase 4: a pending retry from a previous power-on is cancelled."""
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=True)
        sw._api.send_command = MagicMock()

        async def _go():
            # Pre-load a long-running retry task that should be cancelled
            async def _slow():
                await asyncio.sleep(3600)

            sw._retry_task = asyncio.create_task(_slow())
            await asyncio.sleep(0)  # let it schedule
            assert not sw._retry_task.done()

            old_task = sw._retry_task
            with patch("custom_components.delonghi_coffee.switch.asyncio.sleep", new=_noop_sleep):
                await sw.async_turn_on()

            # Yield so the cancellation finishes propagating before we check.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await old_task
            assert old_task.cancelled() or old_task.done()
            # New retry task installed and different from the old one
            assert sw._retry_task is not None
            assert sw._retry_task is not old_task
            # Cleanup
            sw._retry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sw._retry_task

        asyncio.run(_go())


class TestPowerOffPostCommandFailure:
    def test_off_post_command_ping_swallowed(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.send_command = MagicMock()
        sw._api.ping_connected = MagicMock(side_effect=DeLonghiApiError("post off"))

        asyncio.run(sw.async_turn_off())
        # Still completes, assumed_on = False
        assert sw._assumed_on is False
        sw._api.send_command.assert_called_once()

    def test_off_post_command_ping_unsupported_falls_back(self):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.async_write_ha_state = MagicMock()
        sw._api.send_command = MagicMock()
        sw._api.ping_connected = MagicMock(return_value=False)
        sw._api.request_monitor = MagicMock()

        asyncio.run(sw.async_turn_off())
        sw._api.request_monitor.assert_called_once()


class TestBlockingAlarmsAnnouncement:
    """v1.6.0-beta.12: turn_on with blocking alarms must surface them."""

    def test_no_blocking_alarms_is_silent(self, caplog):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        sw.coordinator.data = {"machine_state": "Off", "alarms": []}

        sw._announce_blocking_alarms_for_power_on()

        # Must not warn, must not schedule notifications.
        assert "blocking alarms active" not in caplog.text
        hass.services.async_call.assert_not_called() if hasattr(hass.services, "async_call") else None

    def test_only_advisory_alarms_is_silent(self, caplog):
        sw = _make_switch()
        hass = _make_hass()
        sw.hass = hass
        # Descale (bit 2) + Cleaning (bit 16) — both advisory, never blocking
        sw.coordinator.data = {
            "machine_state": "Off",
            "alarms": [
                {"bit": 2, "name": "Descale Needed"},
                {"bit": 16, "name": "Cleaning Needed"},
            ],
        }

        sw._announce_blocking_alarms_for_power_on()

        assert "blocking alarms active" not in caplog.text

    def test_water_tank_empty_warns_and_notifies(self, caplog):
        import logging

        caplog.set_level(logging.WARNING, logger="custom_components.delonghi_coffee.switch")
        sw = _make_switch()
        hass = _make_hass()
        # Capture the persistent_notification call
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()
        sw.hass = hass
        sw.coordinator.data = {
            "machine_state": "Off",
            "alarms": [{"bit": 0, "name": "Water Tank Empty"}],
        }

        async def _go():
            sw._announce_blocking_alarms_for_power_on()
            await asyncio.sleep(0)  # let the scheduled task run

        asyncio.run(_go())

        # Log warning surfaces the alarm name
        assert "Water Tank Empty" in caplog.text
        # persistent_notification was scheduled
        assert hass.services.async_call.called
        args, kwargs = hass.services.async_call.call_args
        assert args[0] == "persistent_notification"
        assert args[1] == "create"
        payload = args[2]
        assert "Water Tank Empty" in payload["message"]
        assert sw._dsn in payload["title"]

    def test_multiple_blocking_alarms_listed(self, caplog):
        import logging

        caplog.set_level(logging.WARNING, logger="custom_components.delonghi_coffee.switch")
        sw = _make_switch()
        hass = _make_hass()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()
        sw.hass = hass
        sw.coordinator.data = {
            "machine_state": "Off",
            "alarms": [
                {"bit": 0, "name": "Water Tank Empty"},
                {"bit": 2, "name": "Descale Needed"},  # advisory
                {"bit": 12, "name": "Hydraulic Problem"},
            ],
        }

        async def _go():
            sw._announce_blocking_alarms_for_power_on()
            await asyncio.sleep(0)

        asyncio.run(_go())

        # Both blocking alarms named, advisory one not in the warning
        assert "Water Tank Empty" in caplog.text
        assert "Hydraulic Problem" in caplog.text
        # Notification message listed both blocking alarms
        payload = hass.services.async_call.call_args[0][2]
        assert "Water Tank Empty" in payload["message"]
        assert "Hydraulic Problem" in payload["message"]

    def test_announce_never_aborts_turn_on(self, caplog):
        """Even if the persistent_notification call raises, turn_on proceeds."""
        sw = _make_switch()
        hass = _make_hass()
        hass.services = MagicMock()
        hass.services.async_call = MagicMock(side_effect=RuntimeError("notify down"))
        sw.hass = hass
        sw.coordinator.data = {
            "machine_state": "Off",
            "alarms": [{"bit": 0, "name": "Water Tank Empty"}],
        }

        # Must not raise
        sw._announce_blocking_alarms_for_power_on()

    def test_deferred_water_does_not_hide_other_alarms(self, caplog):
        sw = _make_switch()
        sw.hass = _make_hass()
        sw.hass.services.async_call = AsyncMock()
        sw.coordinator.data = {
            "machine_state": "Off",
            "alarms": [{"bit": 0, "name": "Water Tank Empty"}, {"bit": 12, "name": "Hydraulic Problem"}],
        }

        async def run():
            sw._announce_blocking_alarms_for_power_on(exclude_water=True)
            await asyncio.sleep(0)

        asyncio.run(run())
        payload = sw.hass.services.async_call.call_args.args[2]
        assert "Hydraulic Problem" in payload["message"]
        assert "Water Tank Empty" not in payload["message"]
        assert "Hydraulic Problem" in caplog.text
        assert payload["title"].startswith("Coffee machine blocked")

    @pytest.mark.parametrize(
        ("state", "alarms", "notified"),
        [
            ("Ready", [{"bit": 0, "name": "Water Tank Empty"}], False),
            ("Turning On", [], False),
            ("Off", [{"bit": 0, "name": "Water Tank Empty"}], False),
            ("Turning On", [{"bit": 0, "name": "Water Tank Empty"}], True),
        ],
    )
    def test_deferred_water_requires_persistent_alarm_while_turning_on(self, state, alarms, notified):
        sw = _make_switch()
        sw.hass = _make_hass()
        sw.hass.services.async_call = AsyncMock()
        sw.coordinator.data = {"machine_state": state, "alarms": alarms}

        async def run():
            with patch.object(switch_mod, "_WATER_ALARM_DELAY", 0):
                await sw._check_water_alarm_after_power_on()
                await asyncio.sleep(0)

        asyncio.run(run())
        assert sw.hass.services.async_call.called is notified

    def test_water_alarm_task_cancelled_on_removal(self):
        async def run():
            sw = _make_switch()
            sw._water_alarm_task = asyncio.create_task(asyncio.sleep(3600))
            task = sw._water_alarm_task
            await sw.async_will_remove_from_hass()
            assert task.cancelled()
            assert sw._water_alarm_task is None

        asyncio.run(run())

    def test_water_alarm_keeps_other_current_blocking_alarms(self):
        async def run():
            sw = _make_switch()
            sw.hass = _make_hass()
            sw.hass.services.async_call = AsyncMock()
            sw.coordinator.data = {
                "machine_state": "Turning On",
                "alarms": [{"bit": 0, "name": "Water Tank Empty"}, {"bit": 12, "name": "Hydraulic Problem"}],
            }
            with patch.object(switch_mod, "_WATER_ALARM_DELAY", 0):
                await sw._check_water_alarm_after_power_on()
                await asyncio.sleep(0)
            message = sw.hass.services.async_call.call_args.args[2]["message"]
            assert "Water Tank Empty" in message
            assert "Hydraulic Problem" in message

        asyncio.run(run())

    def test_no_water_or_retry_task_created_after_removal_during_power_send(self):
        async def run():
            sw = _make_switch()
            sw._model = "DL-millcore"
            sw.hass = _make_hass()
            entered = asyncio.Event()
            release = asyncio.Event()

            async def send(_command):
                entered.set()
                await release.wait()
                return True

            sw.coordinator.send_command_lan = send
            with patch.object(switch_mod, "_WAKE_DELAY", 0):
                power_on = asyncio.create_task(sw.async_turn_on())
                await entered.wait()
                await sw.async_will_remove_from_hass()
                release.set()
                await power_on
            assert sw._water_alarm_task is None
            assert sw._retry_task is None

        asyncio.run(run())

    def test_turn_off_cancels_water_task_created_while_waiting_for_lock(self):
        async def run():
            sw = _make_switch()
            sw.hass = _make_hass()
            await sw._cmd_lock.acquire()
            power_off = asyncio.create_task(sw.async_turn_off())
            await asyncio.sleep(0)
            sw._water_alarm_task = asyncio.create_task(asyncio.sleep(3600))
            alarm_task = sw._water_alarm_task
            sw._cmd_lock.release()
            await power_off
            await asyncio.sleep(0)
            assert alarm_task.cancelled()

        asyncio.run(run())

    @pytest.mark.parametrize(
        ("state", "alarms", "dismissed"),
        [("Ready", [], True), ("Ready", [{"bit": 12}], False), ("Ready", None, False), ("Off", [], False)],
    )
    def test_notification_cleared_only_on_known_nonblocking_state(self, state, alarms, dismissed):
        async def run():
            sw = _make_switch()
            sw.hass = _make_hass()
            sw.hass.services.async_call = AsyncMock()
            sw._blocking_alarm_notified = True
            sw.coordinator.data = {"machine_state": state, "alarms": alarms}
            sw._reconcile_monitor_state()
            await asyncio.sleep(0)
            assert sw.hass.services.async_call.called is dismissed
            if dismissed:
                assert sw.hass.services.async_call.call_args.args[:2] == ("persistent_notification", "dismiss")
                assert sw.hass.services.async_call.call_args.kwargs["blocking"] is True
                assert sw._blocking_alarm_notified is False

        asyncio.run(run())

    def test_failed_dismissal_is_retried_on_next_update(self):
        async def run():
            sw = _make_switch()
            sw.hass = _make_hass()
            sw.hass.services.async_call = AsyncMock(side_effect=[RuntimeError("unavailable"), None])
            sw._blocking_alarm_notified = True
            sw.coordinator.data = {"machine_state": "Ready", "alarms": []}
            sw._reconcile_monitor_state()
            await asyncio.sleep(0)
            assert sw._blocking_alarm_notified is True
            sw._reconcile_monitor_state()
            await asyncio.sleep(0)
            assert sw.hass.services.async_call.await_count == 2
            assert sw._blocking_alarm_notified is False

        asyncio.run(run())

    def test_failed_dismissal_scheduling_is_retried_on_next_update(self):
        async def run():
            sw = _make_switch()
            sw.hass = _make_hass()
            scheduler = sw.hass.async_create_task
            sw.hass.services.async_call = AsyncMock()
            sw._blocking_alarm_notified = True
            sw.coordinator.data = {"machine_state": "Ready", "alarms": []}
            sw.hass.async_create_task = MagicMock(side_effect=RuntimeError("unavailable"))
            sw._reconcile_monitor_state()
            assert sw._blocking_alarm_notified is True
            sw.hass.async_create_task = scheduler
            sw._reconcile_monitor_state()
            await asyncio.sleep(0)
            assert sw.hass.services.async_call.await_count == 1
            assert sw._blocking_alarm_notified is False

        asyncio.run(run())

    @pytest.mark.parametrize(("model", "deferred"), [("DL-millcore", True), ("DL-striker-cb", False)])
    def test_turn_on_defers_water_only_for_millcore(self, model, deferred):
        async def run():
            sw = _make_switch()
            sw._model = model
            sw.hass = _make_hass()
            sw._api.cloud_monitor_reliable = False
            sw.coordinator.lan_session_alive.return_value = False
            sw.coordinator.data = {"machine_state": "Off", "alarms": [{"bit": 0, "name": "Water Tank Empty"}]}
            with (
                patch.object(switch_mod, "_WAKE_DELAY", 0),
                patch.object(sw, "_announce_blocking_alarms_for_power_on") as announce,
                patch.object(sw, "_check_water_alarm_after_power_on", new_callable=AsyncMock) as check,
            ):
                await sw.async_turn_on()
                await asyncio.sleep(0)
                announce.assert_called_once_with(exclude_water=deferred)
                assert check.await_count == int(deferred)
                await sw.async_will_remove_from_hass()

        asyncio.run(run())
