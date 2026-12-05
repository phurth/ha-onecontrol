"""Hold-to-run covers (ha_onecontrol.hold_cover).

A cover in hold mode runs only while hold calls keep arriving, like holding the
physical panel button: each call pushes a deadline out, and the repeater sends
STOP once it lapses. Built for Home Assistant 2026.12's "Button held" trigger,
which repeats at an interval while a physical button is held.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from custom_components.ha_onecontrol.coordinator import OneControlCoordinator
from .test_cover_repeater import COVER_KEY, DEVICE_ID, EXTEND, RepeaterHarness


def _hold(harness: RepeaterHarness, window: float) -> None:
    c = harness.coordinator
    c._cover_hold_until = {COVER_KEY: time.monotonic() + window}
    c._cover_hold_direction = {COVER_KEY: EXTEND}
    c._cover_hold_starting = set()


def test_hold_stops_once_the_window_lapses() -> None:
    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0)
        _hold(harness, 0.4)
        await asyncio.wait_for(harness.run(), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert harness.commands, "the motor never started"
    assert [label for label, _ in harness.stops] == ["cover STOP (hold-released)"]
    ran = harness.stops[0][1] - harness.commands[0]
    assert 0.3 <= ran <= 0.8, f"ran {ran:.2f}s for a 0.4s hold window"
    assert harness.coordinator._cover_hold_until == {}, "hold mode not cleared on exit"


def test_repeated_hold_calls_keep_it_running() -> None:
    """Calls every 0.1s for ~0.8s with a 0.3s window: runs ~1.1s, not 0.3s."""

    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0)
        _hold(harness, 0.3)

        async def keep_holding() -> None:
            end = time.monotonic() + 0.8
            while time.monotonic() < end:
                harness.coordinator._cover_hold_until[COVER_KEY] = time.monotonic() + 0.3
                await asyncio.sleep(0.1)

        await asyncio.wait_for(asyncio.gather(harness.run(), keep_holding()), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    ran = harness.stops[0][1] - harness.commands[0]
    assert harness.stops[0][0] == "cover STOP (hold-released)"
    assert 0.9 <= ran <= 1.6, f"ran {ran:.2f}s; expected ~1.1s (held 0.8s + 0.3s window)"


def test_a_hold_outlasts_the_travel_time() -> None:
    """Held past the travel time: keeps running (no stop/restart pause), stops on release."""

    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=0.3)
        _hold(harness, 0.3)

        async def keep_holding() -> None:
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
                harness.coordinator._cover_hold_until[COVER_KEY] = time.monotonic() + 0.3
                await asyncio.sleep(0.1)

        await asyncio.wait_for(asyncio.gather(harness.run(), keep_holding()), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert [label for label, _ in harness.stops] == ["cover STOP (hold-released)"]
    ran = harness.stops[0][1] - harness.commands[0]
    assert ran >= 1.0, f"stopped after {ran:.2f}s, inside the hold (travel time 0.3s)"


def test_hold_cap_still_stops_a_hold(monkeypatch) -> None:
    from custom_components.ha_onecontrol import coordinator as coordinator_module

    monkeypatch.setattr(coordinator_module, "COVER_HOLD_MAX_S", 0.4)

    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0)
        _hold(harness, 30.0)
        await asyncio.wait_for(harness.run(), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert [label for label, _ in harness.stops] == ["cover STOP (safety-ceiling)"]


def test_cleared_hold_mode_stops() -> None:
    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0)
        _hold(harness, 30.0)

        async def clear_soon() -> None:
            await asyncio.sleep(0.4)
            harness.coordinator._cover_hold_until.clear()

        await asyncio.wait_for(asyncio.gather(harness.run(), clear_soon()), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert [label for label, _ in harness.stops] == ["cover STOP (hold-released)"]


def test_hold_released_before_the_motor_started() -> None:
    """A tap shorter than the session setup never energises the motor."""

    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0, session_open=False, session_setup_delay=0.5)
        _hold(harness, 0.2)
        await asyncio.wait_for(harness.run(), timeout=5)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert harness.commands == [], "a COMMAND was written after the hold had lapsed"
    assert [label for label, _ in harness.stops] == ["cover STOP (hold-released)"]


# ── async_cover_hold: start vs extend ────────────────────────────────────


class _HoldCoordinator:
    """Just the state async_cover_hold uses, with async_cover recorded."""

    @staticmethod
    def make(*, is_can: bool = True) -> Any:
        c = object.__new__(OneControlCoordinator)
        c._is_can_ble = is_can
        c._cover_command_tasks = {}
        c._cover_hold_until = {}
        c._cover_hold_direction = {}
        c._cover_hold_starting = set()
        c.calls = []

        async def async_cover(table_id, device_id, direction, hold=False):
            c.calls.append((table_id, device_id, direction, hold))
            if not hold:
                c._clear_cover_hold(c._cover_key_for(table_id, device_id))

        c.async_cover = async_cover
        return c


def test_first_hold_starts_and_later_holds_only_extend() -> None:
    async def scenario():
        c = _HoldCoordinator.make()
        await c.async_cover_hold(0, DEVICE_ID, 0x01, 1.0)
        assert c.calls == [(0, DEVICE_ID, 0x01, True)]
        first = c._cover_hold_until[COVER_KEY]
        # A repeater is now running for that key.
        c._cover_command_tasks[COVER_KEY] = asyncio.ensure_future(asyncio.sleep(1))
        await asyncio.sleep(0.05)
        await c.async_cover_hold(0, DEVICE_ID, 0x01, 1.0)
        assert len(c.calls) == 1, "a repeat restarted the motor instead of extending"
        assert c._cover_hold_until[COVER_KEY] > first
        # The other direction takes over.
        await c.async_cover_hold(0, DEVICE_ID, 0x02, 1.0)
        assert c.calls[-1] == (0, DEVICE_ID, 0x02, True)
        c._cover_command_tasks[COVER_KEY].cancel()

    asyncio.run(scenario())


def test_repeats_during_session_setup_do_not_start_twice() -> None:
    async def scenario():
        c = _HoldCoordinator.make()
        gate = asyncio.Event()

        async def slow_cover(table_id, device_id, direction, hold=False):
            c.calls.append((table_id, device_id, direction, hold))
            await gate.wait()  # CAN session setup in progress

        c.async_cover = slow_cover
        first = asyncio.ensure_future(c.async_cover_hold(0, DEVICE_ID, 0x01, 1.0))
        await asyncio.sleep(0.01)
        for _ in range(3):
            await c.async_cover_hold(0, DEVICE_ID, 0x01, 1.0)
        assert len(c.calls) == 1
        gate.set()
        await first
        assert c._cover_hold_starting == set()

    asyncio.run(scenario())


def test_normal_commands_leave_hold_mode() -> None:
    async def scenario():
        c = _HoldCoordinator.make()
        await c.async_cover_hold(0, DEVICE_ID, 0x01, 1.0)
        await c.async_cover(0, DEVICE_ID, 0x00)  # stop_cover
        assert c._cover_hold_until == {} and c._cover_hold_direction == {}

    asyncio.run(scenario())


def test_cover_key_matches_the_repeaters() -> None:
    can = _HoldCoordinator.make(is_can=True)
    myrv = _HoldCoordinator.make(is_can=False)
    assert can._cover_key_for(5, DEVICE_ID) == COVER_KEY  # CAN: always table 0
    assert myrv._cover_key_for(5, DEVICE_ID) == "05:0c"


def test_stop_while_running_uses_the_runs_session() -> None:
    """User STOP mid-run: no second session; the run's session is released once."""

    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0)
        c = harness.coordinator
        _hold(harness, 30.0)
        task = asyncio.ensure_future(harness.run())
        c._cover_command_tasks[COVER_KEY] = task
        await asyncio.sleep(0.4)
        calls_before = harness.session_setup_calls
        await c.async_can_cover(DEVICE_ID, 0x00)
        await asyncio.gather(task, return_exceptions=True)
        await harness.settle()
        harness.calls_after_stop = harness.session_setup_calls - calls_before  # type: ignore[attr-defined]
        return harness

    harness = asyncio.run(scenario())
    assert harness.calls_after_stop == 0, "STOP opened another session"  # type: ignore[attr-defined]
    assert [label for label, _ in harness.stops] == ["cover STOP (user)"]
    assert harness.closed_sessions == [(DEVICE_ID, "cover movement finished")]
    last_command = max(harness.commands)
    assert last_command <= harness.stops[0][1], "a direction COMMAND went out after the STOP"


def test_stop_with_nothing_running_releases_its_session() -> None:
    async def scenario() -> RepeaterHarness:
        harness = RepeaterHarness(travel=10.0, session_open=False)
        c = harness.coordinator

        async def _advertise(*_args: Any, **_kwargs: Any) -> None:
            return None

        c._advertise_can_local_host_identity = _advertise  # type: ignore[method-assign]
        await c.async_can_cover(DEVICE_ID, 0x00)
        await harness.settle()
        return harness

    harness = asyncio.run(scenario())
    assert harness.session_setup_calls == 1
    assert harness.closed_sessions == [(DEVICE_ID, "cover stopped")]
