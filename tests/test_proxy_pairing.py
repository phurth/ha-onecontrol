"""Push-to-pair through an ESPHome proxy (issue #24).

1. A proxy that already holds the bond is not asked to pair on every connect;
   Step 1 pairs once only if the gateway asks for an encrypted link.
2. When the gateway keeps refusing with insufficient authentication, the
   coordinator stops retrying fast, raises a repair issue asking for Connect,
   and connects at once when the advertisement shows pairing open.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bleak.exc import BleakError

from custom_components.ha_onecontrol import coordinator as coordinator_module
from custom_components.ha_onecontrol.const import CONF_BONDED_SOURCE
from custom_components.ha_onecontrol.coordinator import (
    _AUTH_REFUSALS_BEFORE_REPAIR,
    _AWAITING_CONNECT_RETRY_S,
    _PAIRING_HANG_RETRY_S,
    _PAIRING_HANG_WINDOW_S,
    OneControlCoordinator,
)
from custom_components.ha_onecontrol.protocol.advertisement import (
    LIPPERT_MANUFACTURER_ID,
)

PROXY = "66:77:88:99:AA:BB"
LOCAL = "00:11:22:33:44:55"
INSUFFICIENT = BleakError(
    "Bluetooth GATT Error address=AA:BB:CC:DD:EE:24 handle=58 error=5 "
    "description=Insufficient authentication"
)


def _coordinator(**attrs: object) -> OneControlCoordinator:
    coordinator = object.__new__(OneControlCoordinator)
    hass = MagicMock()
    hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, name: coro.close()
    )
    defaults = {
        "address": "AA:BB:CC:DD:EE:24",
        "hass": hass,
        "entry": SimpleNamespace(
            entry_id="entry1", title="OneControl", options={CONF_BONDED_SOURCE: PROXY}
        ),
        "_closed": False,
        "_connected": False,
        "_authenticated": False,
        "_client": None,
        "_pairing_method": "push_button",
        "_gateway_family": "legacy",
        "_can_ble_confirmed": False,
        "_local_adapter_macs": frozenset({LOCAL.replace(":", "")}),
        "_link_via_proxy": False,
        "_proxy_pair_skipped": False,
        "_auth_refusals": 0,
        "_pair_skipped_this_attempt": False,
        "_proxy_skip_suspended": False,
        "_attempt_reached_step1": True,
        "_awaiting_connect_press": False,
        "_pairing_adv_unsub": None,
        "_pairing_adv_last_trigger": 0.0,
        "_pairing_hang_at": 0.0,
        "_pinned_sources": frozenset(),
        "_fallback_sources": frozenset(),
        "_pinned_device_paths": frozenset(),
        "_current_connect_source": None,
        "_connect_adapter": None,
        "connection_source": None,
        "_connect_lock": asyncio.Lock(),
        "_reconnect_task": None,
        "_reconnect_generation": 0,
        "_consecutive_failures": 0,
        "_pin_refused": False,
        "_pin_already_bonded": False,
        "_cover_command_tasks": {},
        "_instance_tag": "test",
    }
    defaults.update(attrs)
    for name, value in defaults.items():
        setattr(coordinator, name, value)
    return coordinator


@pytest.fixture
def ir(monkeypatch):
    registry = MagicMock()
    monkeypatch.setattr(coordinator_module, "ir", registry)
    return registry


@pytest.fixture
def bt(monkeypatch):
    bluetooth = MagicMock()
    unsub = MagicMock()
    bluetooth.async_register_callback.return_value = unsub
    bluetooth.unsub = unsub
    monkeypatch.setattr(coordinator_module, "bluetooth", bluetooth)
    return bluetooth


# ── Telling a proxy link from a local one ─────────────────────────────


@pytest.mark.parametrize(
    ("source", "device_path", "expected"),
    [
        (PROXY, None, True),  # proxy: scanner source, no BlueZ object
        (LOCAL, "/org/bluez/hci0/dev_EC_64_C9_B9_C6_4A", False),
        (LOCAL, None, False),  # a local adapter whose path could not be read
        (None, None, False),  # path unknown: keep the old behaviour
    ],
)
def test_connection_path_marks_proxy_links(monkeypatch, source, device_path, expected) -> None:
    monkeypatch.setattr(
        coordinator_module,
        "connection_path",
        lambda client: SimpleNamespace(
            source=source, device_path=device_path, describe=lambda: "x"
        ),
    )
    coordinator = _coordinator()
    asyncio.run(coordinator._check_connection_path(object()))
    assert coordinator._link_via_proxy is expected


def test_proxy_holds_bond_only_for_the_stored_proxy() -> None:
    coordinator = _coordinator(_link_via_proxy=True, connection_source=PROXY.lower())
    assert coordinator._proxy_holds_bond()

    coordinator.entry.options = {CONF_BONDED_SOURCE: "11:22:33:44:55:66"}
    assert not coordinator._proxy_holds_bond()

    coordinator.entry.options = {}
    assert not coordinator._proxy_holds_bond()

    local = _coordinator(_link_via_proxy=False, connection_source=PROXY)
    assert not local._proxy_holds_bond()


# ── pair() on connect ─────────────────────────────────────────────────


class _Client:
    def __init__(self, reads=None, pair_result=True, pair_exc=None) -> None:
        self.reads = list(reads or [])
        self.pair_calls = 0
        self.pair_result = pair_result
        self.pair_exc = pair_exc

    async def pair(self) -> bool:
        self.pair_calls += 1
        if self.pair_exc:
            raise self.pair_exc
        return self.pair_result

    async def read_gatt_char(self, uuid):
        item = self.reads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _finish_connect_stubs(coordinator: OneControlCoordinator) -> None:
    """Stub everything _finish_connect does after the pairing block."""

    async def no_services(client, attempts, delay):
        return None

    async def noop(client):
        return None

    coordinator._push_button_dbus_ok = False
    coordinator._pin_agent_ctx = None
    coordinator._is_can_ble = False
    coordinator._has_can_write = False
    coordinator.async_set_updated_data = MagicMock()
    coordinator._build_data = MagicMock(return_value={})
    coordinator._discover_services = no_services
    coordinator._authenticate_step1 = noop
    coordinator._enable_notifications = noop


def test_bonded_proxy_is_not_asked_to_pair(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "NOTIFICATION_ENABLE_DELAY", 0)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_sleep)
    coordinator = _coordinator(_link_via_proxy=True, connection_source=PROXY)
    _finish_connect_stubs(coordinator)
    client = _Client()

    asyncio.run(coordinator._finish_connect(client))

    assert client.pair_calls == 0
    assert coordinator._proxy_pair_skipped


def test_failed_skip_attempt_pairs_next_time() -> None:
    """If skipping pair() fails, the next attempts pair as before."""
    coordinator = _coordinator(_link_via_proxy=True, connection_source=PROXY)
    assert coordinator._proxy_holds_bond()
    attempts = []

    async def try_connect(attempt):
        attempts.append(attempt)
        if attempt == 1:
            coordinator._pair_skipped_this_attempt = True
            raise BleakError("Not connected")
        # Second attempt: the skip is suspended, so pair() would run.
        assert not coordinator._proxy_holds_bond()
        coordinator._authenticated = True

    coordinator._try_connect = try_connect
    coordinator._client = None

    async def run():
        orig_sleep = asyncio.sleep
        coordinator_module.asyncio.sleep = _no_sleep
        try:
            await coordinator._do_connect()
        finally:
            coordinator_module.asyncio.sleep = orig_sleep

    asyncio.run(run())

    assert attempts == [1, 2]
    # Authenticated again: skipping resumes on the next connect.
    assert not coordinator._proxy_skip_suspended
    assert coordinator._proxy_holds_bond()


def test_unbonded_proxy_still_pairs(monkeypatch) -> None:
    """First pairing (or a different proxy): pair() as before."""
    monkeypatch.setattr(coordinator_module, "NOTIFICATION_ENABLE_DELAY", 0)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_sleep)
    checked = []

    async def bluez_bonded(*args):
        checked.append(args)
        return False

    monkeypatch.setattr(coordinator_module, "async_is_locally_bonded", bluez_bonded)
    coordinator = _coordinator(
        _link_via_proxy=True,
        connection_source=PROXY,
        entry=SimpleNamespace(entry_id="e", title="t", options={}),
    )
    _finish_connect_stubs(coordinator)
    client = _Client(pair_result=False)

    asyncio.run(coordinator._finish_connect(client))

    assert client.pair_calls == 1
    assert not coordinator._proxy_pair_skipped
    # A proxy bond is invisible to BlueZ, so BlueZ is not asked.
    assert checked == []


def test_local_link_keeps_the_bluez_bond_check(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "NOTIFICATION_ENABLE_DELAY", 0)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_sleep)
    checked = []

    async def bluez_bonded(*args):
        checked.append(args)
        return True

    monkeypatch.setattr(coordinator_module, "async_is_locally_bonded", bluez_bonded)
    coordinator = _coordinator(_link_via_proxy=False, connection_source=LOCAL)
    _finish_connect_stubs(coordinator)
    client = _Client(pair_result=False)

    asyncio.run(coordinator._finish_connect(client))

    assert client.pair_calls == 1
    assert len(checked) == 1


async def _no_sleep(*args, **kwargs):
    return None


# ── Step 1: pair once only if the gateway asks for encryption ─────────


def test_step1_pairs_once_when_the_skipped_proxy_link_is_unencrypted(monkeypatch) -> None:
    coordinator = _coordinator(_proxy_pair_skipped=True, connection_source=PROXY)
    coordinator.async_set_updated_data = MagicMock()
    coordinator._build_data = MagicMock(return_value={})
    client = _Client(reads=[INSUFFICIENT, b"Unlocked"])

    asyncio.run(coordinator._authenticate_step1(client))

    assert client.pair_calls == 1
    assert coordinator._authenticated


def test_step1_gives_up_when_the_proxy_cannot_pair() -> None:
    coordinator = _coordinator(_proxy_pair_skipped=True, connection_source=PROXY)
    client = _Client(
        reads=[INSUFFICIENT],
        pair_exc=BleakError("Pairing failed due to error: 86"),
    )

    asyncio.run(coordinator._authenticate_step1(client))

    assert client.pair_calls == 1
    assert not coordinator._authenticated


def test_step1_without_a_skipped_pair_does_not_pair_again() -> None:
    coordinator = _coordinator(_proxy_pair_skipped=False)
    client = _Client(reads=[INSUFFICIENT])

    asyncio.run(coordinator._authenticate_step1(client))

    assert client.pair_calls == 0
    assert not coordinator._authenticated


# ── Lost pairing: stop hammering, ask for Connect ─────────────────────


def test_repeated_refusals_raise_the_repair_issue(ir, bt) -> None:
    coordinator = _coordinator()
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR - 1):
        coordinator._note_auth_refusal(INSUFFICIENT)
    assert not coordinator._awaiting_connect_press
    ir.async_create_issue.assert_not_called()

    coordinator._note_auth_refusal(INSUFFICIENT)

    assert coordinator._awaiting_connect_press
    ir.async_create_issue.assert_called_once()
    assert ir.async_create_issue.call_args.args[2] == "connect_press_needed_entry1"
    bt.async_register_callback.assert_called_once()


def test_other_failures_do_not_count(ir, bt) -> None:
    coordinator = _coordinator()
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR * 2):
        coordinator._note_auth_refusal(BleakError("Not connected"))
        coordinator._note_auth_refusal(TimeoutError())
    assert coordinator._auth_refusals == 0
    assert not coordinator._awaiting_connect_press


@pytest.mark.parametrize(
    "attrs",
    [{"_pairing_method": "pin"}, {"_can_ble_confirmed": True}],
)
def test_pin_and_can_ble_gateways_are_left_alone(ir, bt, attrs) -> None:
    coordinator = _coordinator(**attrs)
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR * 2):
        coordinator._note_auth_refusal(INSUFFICIENT)
    assert not coordinator._awaiting_connect_press
    ir.async_create_issue.assert_not_called()


def test_can_ble_first_connect_is_left_alone(ir, bt) -> None:
    """Error 5 on the CAN-BLE path (not yet confirmed CAN-BLE) does not count.

    E.g. a CAN-BLE gateway whose local adapter vanished after a restart and
    whose connection fell back to an unbonded proxy: pressing Connect is not
    the fix there.
    """
    coordinator = _coordinator(_attempt_reached_step1=False)
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR * 2):
        coordinator._note_auth_refusal(INSUFFICIENT)
    assert coordinator._auth_refusals == 0
    ir.async_create_issue.assert_not_called()


def test_successful_auth_clears_the_issue(ir, bt) -> None:
    coordinator = _coordinator()
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR):
        coordinator._note_auth_refusal(INSUFFICIENT)

    coordinator._clear_auth_refusals()

    assert not coordinator._awaiting_connect_press
    assert coordinator._auth_refusals == 0
    ir.async_delete_issue.assert_called_once()
    bt.unsub.assert_called_once()
    assert coordinator._pairing_adv_unsub is None


def test_awaiting_makes_one_attempt_and_skips_fallbacks(ir, bt) -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)
    attempts = []

    async def refused(attempt):
        attempts.append(attempt)
        raise INSUFFICIENT

    async def direct(adapter):  # must not be reached
        raise AssertionError("direct HCI fallback while waiting for Connect")

    coordinator._try_connect = refused
    coordinator._try_connect_direct = direct

    with pytest.raises(BleakError):
        asyncio.run(coordinator._do_connect())
    assert attempts == [1]


def test_awaiting_slows_the_reconnect_backoff() -> None:
    coordinator = _coordinator(_awaiting_connect_press=True, _consecutive_failures=0)
    delays = []

    async def record(delay, generation):
        delays.append(delay)

    coordinator._reconnect_with_delay = record
    coordinator.hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, name: asyncio.run(coro)
    )

    coordinator._schedule_reconnect()

    assert delays == [_AWAITING_CONNECT_RETRY_S]


def test_awaiting_stops_the_five_second_poll_from_connecting() -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)
    calls = []

    async def connect():
        calls.append(1)

    coordinator.async_connect = connect
    coordinator._build_data = MagicMock(return_value={})

    asyncio.run(coordinator._async_update_data())

    assert calls == []


# ── Connect pressed: the advertisement opens the pairing window ───────


def _advert(pairing_open: bool) -> SimpleNamespace:
    return SimpleNamespace(
        manufacturer_data={LIPPERT_MANUFACTURER_ID: bytes([0x03 if pairing_open else 0x01])},
        service_uuids=[],
    )


def test_pairing_open_advertisement_connects_at_once() -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)
    coordinator._cancel_reconnect = MagicMock()

    coordinator._on_pairing_advertisement(_advert(False), None)
    coordinator.hass.async_create_background_task.assert_not_called()

    coordinator._on_pairing_advertisement(_advert(True), None)
    coordinator.hass.async_create_background_task.assert_called_once()
    coordinator._cancel_reconnect.assert_called_once()

    # Throttled: the flag stays set for the whole window.
    coordinator._on_pairing_advertisement(_advert(True), None)
    coordinator.hass.async_create_background_task.assert_called_once()


def test_pairing_advertisement_ignored_when_not_waiting() -> None:
    coordinator = _coordinator(_awaiting_connect_press=False)
    coordinator._on_pairing_advertisement(_advert(True), None)
    coordinator.hass.async_create_background_task.assert_not_called()


def test_unload_removes_the_watch_and_issue(ir, bt) -> None:
    coordinator = _coordinator()
    for _ in range(_AUTH_REFUSALS_BEFORE_REPAIR):
        coordinator._note_auth_refusal(INSUFFICIENT)
    coordinator._stop_heartbeat = MagicMock()
    coordinator._cancel_startup_bootstrap = MagicMock()
    coordinator._stop_rc_session_janitor = MagicMock()
    coordinator._rc_session_dirty = False
    coordinator._decoder = MagicMock()

    asyncio.run(coordinator.async_disconnect())

    bt.unsub.assert_called_once()
    ir.async_delete_issue.assert_called_once()


# ── Which GATT errors mean "encrypt the link first" ───────────────────


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Bluetooth GATT Error address=X handle=58 error=5 description=Insufficient authentication", True),
        # Issue #24 beta: the gateway answers 15 through an ESPHome proxy.
        ("Bluetooth GATT Error address=X handle=45 error=15 description=Insufficient encryption", True),
        ("ATT error: 0x0f", True),
        ("ATT error: 0x05", True),
        ("Bluetooth GATT Error address=X handle=45 error=133 description=Error", False),
        ("Bluetooth GATT Error address=X handle=45 error=52", False),
        ("Bluetooth GATT Error address=X handle=45 error=150", False),
        ("Not connected", False),
    ],
)
def test_encryption_required_errors(message, expected) -> None:
    assert coordinator_module._is_insufficient_auth(BleakError(message)) is expected


def test_step1_pairs_on_insufficient_encryption_too() -> None:
    coordinator = _coordinator(_proxy_pair_skipped=True, connection_source=PROXY)
    coordinator.async_set_updated_data = MagicMock()
    coordinator._build_data = MagicMock(return_value={})
    client = _Client(
        reads=[
            BleakError(
                "Bluetooth GATT Error address=AA:BB:CC:DD:EE:24 handle=45 "
                "error=15 description=Insufficient encryption"
            ),
            b"Unlocked",
        ]
    )

    asyncio.run(coordinator._authenticate_step1(client))

    assert client.pair_calls == 1
    assert coordinator._authenticated


# ── Pre-connect D-Bus pairing noise on proxy-only paths ──────────────


@pytest.mark.parametrize(
    ("source", "expected"),
    [(PROXY, True), (LOCAL, False), (LOCAL.lower(), False), (None, False)],
)
def test_chosen_source_is_proxy(source, expected) -> None:
    coordinator = _coordinator(_current_connect_source=source)
    assert coordinator._chosen_source_is_proxy() is expected


# ── Connect pressed: pairing accepted but hung (Dec 13 report) ────────


class _HangingClient(_Client):
    async def pair(self) -> bool:
        self.pair_calls += 1
        await asyncio.sleep(3600)
        return True


def test_proxy_pair_is_cut_short_and_recorded(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "_PROXY_PAIR_TIMEOUT_S", 0.01)
    coordinator = _coordinator(
        _link_via_proxy=True, connection_source=PROXY, _awaiting_connect_press=True
    )

    with pytest.raises(BleakError, match="did not finish"):
        asyncio.run(coordinator._pair(_HangingClient()))
    assert coordinator._recent_pairing_hang()


def test_esphome_pair_timeout_is_recorded_as_a_hang() -> None:
    coordinator = _coordinator(_link_via_proxy=True, connection_source=PROXY)
    client = _Client(
        pair_exc=BleakError(
            "Timeout waiting for BluetoothDeviceConnectionResponse, "
            "BluetoothDevicePairingResponse after 30.0s"
        )
    )

    with pytest.raises(BleakError):
        asyncio.run(coordinator._pair(client))
    assert coordinator._recent_pairing_hang()


def test_refused_pair_is_not_a_hang() -> None:
    coordinator = _coordinator(_link_via_proxy=True, connection_source=PROXY)
    client = _Client(pair_exc=BleakError("Pairing failed due to error: 86"))

    with pytest.raises(BleakError):
        asyncio.run(coordinator._pair(client))
    assert not coordinator._recent_pairing_hang()


def test_local_pair_has_no_extra_timeout(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "_PROXY_PAIR_TIMEOUT_S", 0.0)
    coordinator = _coordinator(_link_via_proxy=False)
    client = _Client(pair_result=True)

    assert asyncio.run(coordinator._pair(client)) is True
    assert not coordinator._recent_pairing_hang()


def test_push_button_hang_ends_the_attempt(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "NOTIFICATION_ENABLE_DELAY", 0)
    monkeypatch.setattr(coordinator_module, "_PROXY_PAIR_TIMEOUT_S", 0.01)
    coordinator = _coordinator(
        _link_via_proxy=True, connection_source=PROXY, _proxy_skip_suspended=True
    )
    _finish_connect_stubs(coordinator)
    step1 = MagicMock()

    async def record_step1(client):
        step1()

    coordinator._authenticate_step1 = record_step1

    with pytest.raises(BleakError, match="did not finish"):
        asyncio.run(coordinator._finish_connect(_HangingClient()))
    step1.assert_not_called()


def test_step1_hang_ends_the_attempt(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "_PROXY_PAIR_TIMEOUT_S", 0.01)
    coordinator = _coordinator(
        _proxy_pair_skipped=True, _link_via_proxy=True, connection_source=PROXY
    )
    client = _HangingClient(reads=[INSUFFICIENT])

    with pytest.raises(BleakError, match="did not finish"):
        asyncio.run(coordinator._authenticate_step1(client))


def _scheduled_delays(coordinator: OneControlCoordinator) -> list:
    delays = []

    async def record(delay, generation):
        delays.append(delay)

    coordinator._reconnect_with_delay = record
    coordinator.hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, name: asyncio.run(coro)
    )
    return delays


def test_retry_comes_quickly_after_a_hang_while_waiting(monkeypatch) -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)
    delays = _scheduled_delays(coordinator)
    now = coordinator_module.time.monotonic()
    coordinator._pairing_hang_at = now

    # Both the disconnect callback and the failed attempt reschedule.
    coordinator._schedule_reconnect()
    coordinator._schedule_reconnect()
    assert delays == [_PAIRING_HANG_RETRY_S, _PAIRING_HANG_RETRY_S]

    coordinator._pairing_hang_at = now - _PAIRING_HANG_WINDOW_S - 1
    coordinator._schedule_reconnect()
    assert delays[-1] == _AWAITING_CONNECT_RETRY_S


def test_hang_does_not_change_backoff_when_not_waiting() -> None:
    coordinator = _coordinator(_awaiting_connect_press=False)
    delays = _scheduled_delays(coordinator)
    coordinator._pairing_hang_at = coordinator_module.time.monotonic()

    coordinator._schedule_reconnect()

    assert delays and delays[0] != _PAIRING_HANG_RETRY_S


def test_reconnect_is_a_background_task() -> None:
    """Home Assistant's startup must not wait on the retry loop."""
    coordinator = _coordinator()

    coordinator._schedule_reconnect()

    coordinator.hass.async_create_background_task.assert_called_once()
    coordinator.hass.async_create_task.assert_not_called()


def _poll(coordinator: OneControlCoordinator) -> None:
    coordinator._build_data = MagicMock(return_value={})
    coordinator._schedule_reconnect = MagicMock()
    asyncio.run(coordinator._async_update_data())


def test_poll_restarts_a_broken_retry_chain_while_waiting() -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)
    _poll(coordinator)
    coordinator._schedule_reconnect.assert_called_once()


def test_poll_leaves_a_pending_retry_alone() -> None:
    pending = MagicMock()
    pending.done.return_value = False
    coordinator = _coordinator(_awaiting_connect_press=True, _reconnect_task=pending)
    _poll(coordinator)
    coordinator._schedule_reconnect.assert_not_called()


def test_poll_leaves_an_attempt_in_flight_alone() -> None:
    coordinator = _coordinator(_awaiting_connect_press=True)

    async def run() -> None:
        async with coordinator._connect_lock:
            coordinator._build_data = MagicMock(return_value={})
            coordinator._schedule_reconnect = MagicMock()
            await coordinator._async_update_data()

    asyncio.run(run())
    coordinator._schedule_reconnect.assert_not_called()


def test_refusal_soon_after_a_hang_still_continues(monkeypatch) -> None:
    """Only the hang itself ends the attempt early, not the next refusal."""
    monkeypatch.setattr(coordinator_module, "NOTIFICATION_ENABLE_DELAY", 0)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_sleep)
    coordinator = _coordinator(
        _link_via_proxy=True,
        connection_source=PROXY,
        _proxy_skip_suspended=True,
        _pairing_hang_at=coordinator_module.time.monotonic(),
    )
    _finish_connect_stubs(coordinator)
    step1 = MagicMock()

    async def record_step1(client):
        step1()

    coordinator._authenticate_step1 = record_step1
    client = _Client(pair_exc=BleakError("Pairing failed due to error: 86"))

    asyncio.run(coordinator._finish_connect(client))

    step1.assert_called_once()
