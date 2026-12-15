"""Coordinator for OneControl BLE gateway communication.

Manages the BLE connection lifecycle:
  1. Connect via HA Bluetooth (supports ESPHome BT proxy)
  2. Request MTU
  3. Step 1 auth (UNLOCK_STATUS challenge → KEY write)
  4. Enable notifications (DATA_READ, SEED)
  5. Step 2 auth (SEED notification → 16-byte KEY write)
  6. Request device metadata (GetDevicesMetadata 500ms after GatewayInfo)
  7. Stream COBS-decoded events to entity callbacks

Reference: INTERNALS.md § Authentication Flow, § Device Metadata Retrieval
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import logging
import math
import os
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from bleak import BleakClient, BleakGATTCharacteristic, BleakScanner
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .helpers import is_valid_device_id
from ha_ble_pinning import (
    PinnedAdapterUnavailable,
    connection_path,
    path_matches_pin,
    pinned_client_class,
)
from .ble_agent import (
    PinAgentContext,
    async_get_bonded_adapter_macs,
    async_get_bonded_device_paths,
    async_get_local_adapter_macs,
    async_is_locally_bonded,
    is_pin_pairing_supported,
    pair_push_button,
    prepare_pin_agent,
    prepare_push_button_agent,
    remove_bond,
)
from .const import (
    CONF_ADVERTISED_GATEWAY_VERSION,
    AUTH_SERVICE_UUID,
    BLE_MTU_SIZE,
    CAN_READ_CHAR_UUID,
    CAN_VERSION_CHAR_UUID,
    CAN_WRITE_CHAR_UUID,
    CONF_BLUETOOTH_PIN,
    PASSWORD_UNLOCK_CHAR_UUID,
    CONF_BONDED_SOURCE,
    CONF_COVER_SAFETY_TIMEOUT,
    CONF_COVER_TRAVEL,
    CONF_GATEWAY_FAMILY,
    CONF_GATEWAY_PIN,
    CONF_PAIRING_METHOD,
    DATA_READ_CHAR_UUID,
    DATA_SERVICE_UUID,
    DATA_WRITE_CHAR_UUID,
    DEFAULT_COVER_SAFETY_TIMEOUT,
    DEFAULT_GATEWAY_PIN,
    COVER_CEILING_MIN_PAD_S,
    COVER_CEILING_MAX_PAD_S,
    COVER_CEILING_CAP_S,
    COVER_HOLD_MAX_S,
    cover_control_modes,
    COVER_START_TIMEOUT_S,
    COVER_STOP_TIMEOUT_S,
    RC_SESSION_CONFIRMED_RELEASE_S,
    RC_SESSION_IDLE_RELEASE_S,
    RC_SESSION_JANITOR_INTERVAL_S,
    RC_SESSION_RELEASE_TIMEOUT_S,
    DOMAIN,
    GATEWAY_FAMILY_LEGACY,
    GATEWAY_FAMILY_X180T,
    ANDROID_MOBILE_DEVICE_TYPE,
    ONECONTROL_ANDROID_MOBILE_APP_PRODUCT_ID,
    HEARTBEAT_INTERVAL,
    HVAC_CAP_AC,
    HVAC_CAP_GAS,
    HVAC_CAP_HEAT_PUMP,
    HVAC_CAP_MULTISPEED_FAN,
    HVAC_CAP_ELECTRIC_HEAT,
    HVAC_PENDING_WINDOW_S,
    HVAC_PRESET_PENDING_WINDOW_S,
    HVAC_SETPOINT_MAX_RETRIES,
    HVAC_SETPOINT_PENDING_WINDOW_S,
    HVAC_SETPOINT_RETRY_DELAY_S,
    KEY_CHAR_UUID,
    LOCKOUT_CLEAR_THROTTLE,
    NOTIFICATION_ENABLE_DELAY,
    RECONNECT_BACKOFF_BASE,
    RECONNECT_BACKOFF_CAP,
    SEED_CHAR_UUID,
    STALE_CONNECTION_TIMEOUT,
    UNLOCK_STATUS_CHAR_UUID,
    UNLOCK_VERIFY_DELAY,
)
from .protocol.advertisement import parse_gateway_advertisement
from .protocol.cobs import CobsByteDecoder, cobs_encode
from .protocol.commands import CommandBuilder
from .protocol.ids_can_wire import (
    compose_ids_can_extended_wire_frame,
    compose_ids_can_standard_wire_frame,
    decode_ids_can_payload,
    format_ids_can_payload,
    ids_can_message_type_name,
    ids_can_response_name,
    parse_ids_can_wire_frame,
)
from .protocol.events import (
    CoverStatus,
    DeviceLock,
    DeviceMetadata,
    DeviceOnline,
    DimmableLight,
    GatewayInformation,
    GeneratorStatus,
    HourMeter,
    HvacZone,
    LevelerStatus,
    RealTimeClock,
    RelayStatus,
    RgbLight,
    RvStatus,
    SystemLockout,
    TankAlert,
    TankLevel,
    parse_event,
    parse_metadata_response,
)
from .protocol.dtc_codes import get_name as dtc_get_name, is_fault as dtc_is_fault
from .protocol.function_names import get_friendly_name
from .protocol.tea import (
    CAN_BLE_KEY_SEED_CIPHER,
    RC_CYPHER,
    X180T_KEY_SEED_CIPHER,
    calculate_can_ble_key_seed_key,
    calculate_step1_key,
    calculate_step2_key,
    tea_encrypt,
)

_LOGGER = logging.getLogger(__name__)


_ENCRYPTION_REQUIRED_RE = re.compile(
    r"insufficient (authentication|encryption)"
    r"|\berror=(5|15)\b"
    r"|att error: 0x0[5f]\b"
)


def _is_insufficient_auth(exc: BaseException) -> bool:
    """True when a GATT error means "this link must be encrypted".

    ATT 0x05 (insufficient authentication) or 0x0F (insufficient encryption).
    Gateways differ in which one they answer an unencrypted read with: issue
    #24's push-to-pair gateway answers 15 through an ESPHome proxy.
    """
    return bool(_ENCRYPTION_REQUIRED_RE.search(str(exc).lower()))


def _normalize_source(source: str) -> str:
    return source.upper().replace(":", "")


def _is_pin_refusal(exc: BaseException | None) -> bool:
    """True if *exc*, or an exception it wraps, is a pinned-adapter refusal.

    bleak-retry-connector re-raises connect failures as its own exception
    types (``raise … from exc``), so the cause chain has to be walked.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, PinnedAdapterUnavailable):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _pick_local_candidate(
    candidates: list[Any],
    local_macs: set[str],
    bonded_macs: set[str],
    preferred_source: str | None = None,
) -> Any | None:
    """Choose which local HCI adapter's scanner candidate to connect through.

    BlueZ keeps bonds per adapter, so with several local adapters in range the
    one already holding the bond wins.  Next comes *preferred_source* (the
    adapter that last authenticated): gateways that never bond would otherwise
    hop adapters as RSSI fluctuates, and every hop rewrites the stored source
    and reloads the entry.  Only then does the strongest signal decide.
    """
    local = {_normalize_source(m) for m in local_macs}
    bonded = {_normalize_source(m) for m in bonded_macs}
    preferred = _normalize_source(preferred_source or "")
    pool = [c for c in candidates if _normalize_source(c.scanner.source) in local]
    if not pool:
        return None
    return max(
        pool,
        key=lambda c: (
            _normalize_source(c.scanner.source) in bonded,
            _normalize_source(c.scanner.source) == preferred,
            getattr(c.advertisement, "rssi", None) or -127,
        ),
    )

_MAX_PENDING_GET_DEVICES_CMDIDS = 128
_STARTUP_BOOTSTRAP_WAIT_SECONDS = 8.0
# Initial backoff between bootstrap retry attempts (doubles each attempt).
_STARTUP_BOOTSTRAP_BACKOFF_SECONDS = 1.0
# Maximum backoff between bootstrap retry attempts.
_STARTUP_BOOTSTRAP_MAX_BACKOFF_SECONDS = 30.0
# Total wall-clock seconds to keep retrying bootstrap before giving up.
# Covers gateways that need minutes to fully boot after a power cycle.
_STARTUP_BOOTSTRAP_TIMEOUT_SECONDS = 600.0
# Upper bound on disconnect() when the heartbeat drops a stalled link; past it
# the coordinator tears down without waiting for BlueZ.
_STALLED_DISCONNECT_TIMEOUT_S = 10.0
# Upper bound on everything after the radio link is up: path check, MTU,
# authentication reads/writes, pairing and notification setup.  A GATT call
# that never returns (seen when a gateway drops an unencrypted link mid-read)
# would otherwise hold _connect_lock for good and block every reconnect.
# Generous, because PIN bonding can legitimately take a while.
_FINISH_CONNECT_TIMEOUT_S = 90.0
# A MyRvLink link that has produced no frame at all this long after connecting
# is dropped and retried; nothing else would notice it (the heartbeat only
# starts once the gateway has answered).
_FIRST_FRAME_TIMEOUT_S = 60.0
# Push-to-pair gateways: connect attempts in a row that end with the gateway
# refusing an unencrypted link (ATT error 5) after pairing was tried.  The
# gateway only accepts a new pairing while Connect is pressed, so past this
# the coordinator stops retrying fast and raises a repair issue instead.
_AUTH_REFUSALS_BEFORE_REPAIR = 6
# While waiting for Connect: one attempt this often, plus one as soon as the
# advertisement shows the pairing window open.  Rapid pairing attempts only
# get "repeated attempts" (SMP reason 86) back from the gateway.
_AWAITING_CONNECT_RETRY_S = 30.0
# Lower bound between connects triggered by pairing-open advertisements.
_PAIRING_ADV_TRIGGER_MIN_INTERVAL_S = 10.0
# pair() through a proxy normally finishes in about a second.  One that runs
# longer has hung: the gateway accepted the pairing (so Connect is pressed)
# but never finished it, and the proxy would wait 30 s before giving up.  Cut
# it short so the retry still lands inside the gateway's Connect window.
_PROXY_PAIR_TIMEOUT_S = 15.0
# While waiting for Connect, the retry after such a hang comes this soon
# instead of after _AWAITING_CONNECT_RETRY_S; a hang shows the window is open.
_PAIRING_HANG_RETRY_S = 3.0
# How long after a hang the quick retry still applies (both the disconnect
# callback and the failed attempt schedule a reconnect).
_PAIRING_HANG_WINDOW_S = 20.0
ISSUE_CONNECT_PRESS_NEEDED = "connect_press_needed"


class _PairingHang(BleakError):
    """pair() through a proxy was accepted by the gateway but never finished."""

# Seconds to wait after metadata loads before seeding entities for silent
# (always-off) devices.  Lets the initial BLE event burst settle first.
_METADATA_SEED_DELAY_S = 2.0

# How long entity creation waits for a table's metadata before falling back to
# address-based unique IDs (see entity.py).  Metadata normally lands within a
# few seconds of connecting; retries after a rejection are spaced 10 s apart.
_IDENTITY_GRACE_S = 60.0
# Matches the identity part of a function-based unique ID ("…_fn0030_00").
_IDENTITY_UNIQUE_ID_RE = re.compile(r"_fn[0-9a-f]{4}_[0-9a-f]{2}(?:_\d+)?$")

# IDS-CAN relay command verification/retry tuning.
# V1 gateways can emit delayed DEVICE_STATUS updates after a command even when
# the action actually succeeded, so use a longer confirmation window there.
_CAN_COMMAND_VERIFY_TIMEOUT_S = 3.0
_CAN_COMMAND_VERIFY_TIMEOUT_V1_S = 5.0
_CAN_COMMAND_VERIFY_POLL_S = 0.05

# How often to resend an OPEN/CLOSE cover COMMAND so the motor keeps running
# (device expects repeated COMMANDs while the button is conceptually held).
_COVER_COMMAND_REPEAT_S = 0.2
# Cover travel time is a per-entry option (CONF_COVER_SAFETY_TIMEOUT, with
# per-cover overrides under CONF_COVER_TRAVEL) and the safety ceiling is derived
# from it — see const.py and the cover-travel helpers on the coordinator.
# REMOTE_CONTROL session heartbeat cadence. The X180T motor controller
# terminates the session with RESPONSE.TIMEOUT (0x0F) after ~1s of
# inactivity, so we must heartbeat well under that window (observed
# 2026-08-27: a 4s heartbeat let the session die mid-run).
_RC_SESSION_HEARTBEAT_S = 0.5
# How long to wait for a SESSION_REQUEST_SEED response.  The device answers
# the preflight session queries first, so the seed routinely lands 0.2-0.5s
# after the request (observed 2026-10-27 on a V1 gateway).  A shorter wait
# re-requested the seed while the first answer was still in flight, and the
# late seed was then paired with the second request: the device rejected the
# key (KEY_NOT_CORRECT) and the relay COMMAND that followed was ignored.
_RC_SESSION_SEED_TIMEOUT_S = 1.5
# Pause before re-requesting a seed after a key rejection, so a straggling seed
# response arrives (and is dropped) before the fresh request goes out.
_RC_SESSION_RESEED_SETTLE_S = 0.5
# Function codes for definite on/off relay loads that are NEVER dimmable or RGB.
# Light function codes are intentionally excluded: any light can be wired as a
# relay, dimmable, or RGB device — we cannot tell from function code alone which
# event type the hardware will emit.  Only codes where we are certain the device
# is always a simple relay (pumps, heaters, fans-as-relay) belong here.
_RELAY_SEED_FUNCTION_CODES: frozenset[int] = frozenset({
    5,    # Water Pump
    6,    # Bath Vent
    167,  # Fireplace
    191,  # Fuel Pump
    264,  # Fan
    265,  # Bath Fan
    266,  # Rear Fan
    267,  # Front Fan
    268,  # Kitchen Fan
    269,  # Ceiling Fan
    270,  # Tank Heater
    295,  # Water Heater
    296,  # Water Heaters
    303,  # Waste Valve
    381,  # Holding Tanks Heater
    398,  # Computer Fan
    399,  # Battery Fan
})

# Tank function codes — seeded as TankLevel stubs if not discovered via CAN events.
_TANK_SEED_FUNCTION_CODES: frozenset[int] = frozenset({
    67,  # Fresh Tank
    68,  # Grey Tank
    69,  # Black Tank
})

# IDS-CAN device types that represent H-bridge / cover-capable devices.
_CAN_HBRIDGE_DEVICE_TYPES: frozenset[int] = frozenset({5, 6, 32, 33})
_COVER_STATE_STATUS_BYTES: tuple[int, ...] = (0x00, 0xC0, 0xC2, 0xC3)
# HA cover direction -> IDS-CAN RELAY_TYPE_2 output-state byte.
# HA logical cover direction -> IDS-CAN COMMAND_MODE byte:
#   open/extend  = 0x01 (FORWARD)
#   close/retract = 0x02 (REVERSE)
#   stop = 0x00
# (Verified 2026-08-29: sending 0x02 for "open" made the awning report 0xC3 =
# reverse/closing — the old 0x02/0x03 mapping was the RELAY_TYPE_2_OUTPUT_STATE
# STATUS enum, not the command byte.)
_CAN_HBRIDGE_DIRECTION_BYTE: dict[int, int] = {0x00: 0x00, 0x01: 0x01, 0x02: 0x02}


def _device_key(table_id: int, device_id: int) -> str:
    """Canonical string key for a (table, device) pair."""
    return f"{table_id:02x}:{device_id:02x}"





@dataclass(frozen=True)
class MetadataCommitted:
    """Dispatched to event callbacks when a table's metadata has been committed.

    Entity platforms use it to create entities that were waiting for a stable
    identity (see entity.py).
    """

    table_id: int


@dataclass
class PendingHvacCommand:
    """State of an in-flight HVAC BLE command used by the pending guard and retry logic."""

    table_id: int
    device_id: int
    heat_mode: int
    heat_source: int
    fan_mode: int
    low_trip_f: int
    high_trip_f: int
    is_setpoint_change: bool
    is_preset_change: bool
    sent_at: float        # time.monotonic() timestamp of last send
    retry_count: int = 0


def _decode_v2_ble_can_frames(raw: bytes) -> list[bytes]:
    """Decode a V2 BLE CAN notification into one or more IDS-CAN wire frames.

    V2 BLE notification types (byte 0):
      1 (Packed)       → 4 synthetic 11-bit IDS-CAN frames per device CAN advertisement
      2 (ElevenBit)    → 1 reconstructed 11-bit IDS-CAN frame
      3 (TwentyNineBit) → 1 reconstructed 29-bit IDS-CAN frame

    Returns an empty list when the notification is not in V2 format.

    """
    if not raw or raw[0] not in (0x01, 0x02, 0x03):
        return []

    v2_type = raw[0]

    if v2_type == 0x01:  # Packed
        if len(raw) < 19:
            return []
        device_addr = raw[1]
        network_status = raw[2]
        ids_can_version = raw[3]
        mac = bytes(raw[4:10])
        product_id = bytes(raw[10:12])
        product_instance = raw[12]
        device_type = raw[13]
        function_name = bytes(raw[14:16])
        instance_byte = raw[16]
        device_caps = raw[17]
        status_len = raw[18]
        status_data = bytes(raw[19:19 + status_len])
        return [
            # NETWORK (11-bit type=0): [DLC=8][0][addr][status][version][mac6]
            bytes([8, 0x00, device_addr, network_status, ids_can_version]) + mac,
            # DEVICE_ID (11-bit type=2): [DLC=8][2][addr][prodId2][prodInst][devType][funcName2][inst][caps]
            bytes([8, 0x02, device_addr]) + product_id
            + bytes([product_instance, device_type]) + function_name
            + bytes([instance_byte, device_caps]),
            # DEVICE_STATUS (11-bit type=3): [DLC=statusLen][3][addr][statusData]
            bytes([status_len, 0x03, device_addr]) + status_data,
            # FakeCircuitID (11-bit type=1): [DLC=4][1][addr][0,0,0,0]
            bytes([4, 0x01, device_addr, 0, 0, 0, 0]),
        ]

    if v2_type == 0x02:  # ElevenBit
        if len(raw) < 6:
            return []
        msg_type_byte = raw[3]
        device_addr = raw[4]
        dlc = raw[5]
        data = bytes(raw[6:6 + dlc])
        return [bytes([dlc, msg_type_byte, device_addr]) + data]

    # v2_type == 0x03: TwentyNineBit
    if len(raw) < 6:
        return []
    dlc = raw[5]
    id4 = bytes(raw[1:5])
    data = bytes(raw[6:6 + dlc])
    return [bytes([dlc]) + id4 + data]


def _official_can_ble_gateway_version_from_part(data: bytes) -> str:
    """Decode official CAN-BLE gateway version from software part char bytes.

    Parity: ``GatewayVersionExtensions.GetGatewayVersionFromCharacteristic``.
    The characteristic is eight bytes; bytes 0..4 contain BCD-like decimal
    nibbles for part number and byte 6 is the revision character.

    The observed Unity/X1 CAN-BLE bridge reports software part ``24955-G``
    (descriptor: Bluetooth Gateway Daughter Board XT Assembly).  It behaves like
    a V1 gateway selection while still requiring an explicit REMOTE_CONTROL
    seed/key exchange before relay COMMAND frames are accepted.
    """
    if len(data) != 8:
        return "Unknown"
    part_number = (
        (data[0] & 0x0F) * 10000
        + (data[1] & 0x0F) * 1000
        + (data[2] & 0x0F) * 100
        + (data[3] & 0x0F) * 10
        + (data[4] & 0x0F)
    )
    rev = chr(data[6])
    result = "Unknown"
    for known_part, min_rev, version in (
        (20707, "F", "V1"),
        (24955, "A", "V1"),
        (23357, "A", "V2"),
        (23357, "D", "V2_D"),
    ):
        if part_number == known_part and rev >= min_rev:
            result = version
    return result


class OneControlCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate BLE communication with a OneControl gateway."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.unique_id}",
            update_interval=timedelta(seconds=5),
            always_update=True,
        )
        self.entry = entry
        # Fallback cover travel time (seconds).  Clamped at the point of use so
        # a malformed or out-of-range stored value can neither fail setup of the
        # whole integration nor let the motor run unbounded — the form schema is
        # not the only line of defence.
        self._cover_travel_fallback_s: float = self._clamp_travel_time(
            entry.options.get(CONF_COVER_SAFETY_TIMEOUT, DEFAULT_COVER_SAFETY_TIMEOUT)
        )
        # Which cover control paths the user opted into (see const.cover_control_modes).
        self.cover_timed_enabled, self.cover_hold_enabled = cover_control_modes(entry.options)
        # Per-cover travel-time overrides: {"tt:dd": {"extend": float, "retract": float}}.
        self._cover_travel_overrides: dict[str, dict[str, float]] = self._parse_cover_travel_overrides(
            entry.options.get(CONF_COVER_TRAVEL)
        )
        self.address: str = entry.data[CONF_ADDRESS]
        self.gateway_pin: str = entry.data.get(CONF_GATEWAY_PIN, DEFAULT_GATEWAY_PIN)

        # ── PIN-based pairing (MyRVLink PIN gateways) ─────────────────
        self._pairing_method: str = entry.data.get(CONF_PAIRING_METHOD, "push_button")
        self._gateway_family: str = entry.data.get(
            CONF_GATEWAY_FAMILY, GATEWAY_FAMILY_LEGACY
        )
        self._instance_tag: str = f"{id(self):x}"[-6:]
        # The gateway PIN is used for both BLE bonding and protocol auth.
        # bluetooth_pin is an optional override if the BLE PIN differs.
        # For X180T, BLE pairing is Just Works, so don't use gateway_pin as bluetooth_pin
        bluetooth_pin_default = "" if self._gateway_family == GATEWAY_FAMILY_X180T else self.gateway_pin
        self._bluetooth_pin: str = entry.data.get(
            CONF_BLUETOOTH_PIN, bluetooth_pin_default
        )
        if self.is_x180t_gateway and self._pairing_method != "pin":
            if self._bluetooth_pin:
                _LOGGER.warning(
                    "X180T push-button gateway %s ignoring configured bluetooth_pin; using Just Works pairing",
                    self.address,
                )
            self._bluetooth_pin = ""
        self._pin_agent_ctx: PinAgentContext | None = None  # active D-Bus agent context
        self._pin_dbus_succeeded: bool = False  # bonding completed this session
        self._pin_already_bonded: bool = False  # BlueZ "already bonded" seen (sticky — not reset on disconnect)
        self._push_button_dbus_ok: bool = False
        # Source of the adapter/proxy used for the most recent HA-routed connect
        # attempt.  Persisted to config entry options after successful step-1 auth
        # so subsequent connects are pinned to the same adapter (bond affinity).
        self._current_connect_source: str | None = None
        # Local BlueZ adapter (MAC or hciN) carrying the current connection, or
        # None when routed through a proxy.  Bond checks, pairing and bond
        # removal are scoped to it — BlueZ keeps bonds per adapter.
        self._connect_adapter: str | None = None
        # Adapter(s) holding the gateway's BlueZ bond, as normalized MACs and as
        # BlueZ device paths.  When set, connections go only through them
        # (see the ha-ble-pinning library).  Refreshed on every connect attempt.
        self._pinned_sources: frozenset[str] = frozenset()
        self._pinned_device_paths: frozenset[str] = frozenset()
        # A proxy that authenticated before (it holds its own bond); allowed
        # only when no bonded local adapter can take the connection.
        self._fallback_sources: frozenset[str] = frozenset()
        # {adapter MAC: "hciN"} for each local adapter holding the gateway's
        # BlueZ bond, as of the last connect attempt (diagnostic sensor).
        self.bonded_adapters: dict[str, str] = {}
        # Scanner source the current link actually goes through, when known.
        self.connection_source: str | None = None
        # Stored source allowed as the second choice (a proxy with its own bond).
        self.fallback_source: str | None = None
        # True when the last connect failed only because the bonded adapter
        # could not take it.  That says nothing about the bond itself, so it
        # must not count toward stale-bond removal.
        self._pin_refused = False
        # Issue #24 — push-to-pair through an ESPHome proxy.  A proxy keeps its
        # own bond (in its flash), invisible to BlueZ.
        self._local_adapter_macs: frozenset[str] = frozenset()
        # The current link goes through a proxy rather than a local adapter.
        self._link_via_proxy = False
        # pair() was skipped because the proxy already holds the bond; Step 1
        # pairs once only if the gateway then asks for an encrypted link.
        self._proxy_pair_skipped = False
        # pair() was skipped on this attempt (stays set through Step 1).
        self._pair_skipped_this_attempt = False
        # An attempt that skipped pair() failed: pair as before until the
        # next successful authentication, in case this gateway does not
        # encrypt the link on its own before dropping it.
        self._proxy_skip_suspended = False
        # This attempt reached MyRvLink Step 1 (not the CAN-BLE path), so an
        # insufficient-authentication failure is the gateway refusing pairing.
        self._attempt_reached_step1 = False
        # Consecutive attempts refused with insufficient authentication.
        self._auth_refusals = 0
        # Pairing is gone; waiting for the user to press Connect on the panel.
        self._awaiting_connect_press = False
        self._pairing_adv_unsub: Callable[[], None] | None = None
        self._pairing_adv_last_trigger = 0.0
        # monotonic time of the last pair() through a proxy that hung
        self._pairing_hang_at = 0.0

        self._client: BleakClient | None = None
        self._decoder = CobsByteDecoder(use_crc=True)
        self._cmd = CommandBuilder()
        self._authenticated = False
        self._connected = False
        self._connect_lock = asyncio.Lock()
        # Per-table metadata tracking (replaces single _metadata_requested bool)
        self._metadata_requested_tables: set[int] = set()
        self._metadata_loaded_tables: set[int] = set()
        self._metadata_rejected_tables: set[int] = set()
        self._metadata_retry_counts: dict[int, int] = {}   # table_id → 0x0f retry count
        self._metadata_retry_pending: set[int] = set()      # table_ids with a retry task in flight
        self._pending_metadata_cmdids: dict[int, int] = {}  # cmdId → table_id
        self._pending_metadata_entries: dict[int, dict[str, DeviceMetadata]] = {}
        self._pending_get_devices_cmdids: dict[int, int] = {}  # cmdId → table_id
        self._get_devices_loaded_tables: set[int] = set()
        self._get_devices_reject_counts: dict[int, int] = {}  # table_id → consecutive rejection count
        self._bootstrap_waiters: dict[tuple[str, int], asyncio.Future[str]] = {}
        self._startup_bootstrap_task: asyncio.Task | None = None
        self._startup_bootstrap_table_id: int | None = None
        self._unknown_command_counts: dict[int, int] = {}
        self._cmd_correlation_stats: dict[str, int] = {
            "metadata_success_multi_accepted": 0,
            "metadata_success_multi_discarded_get_devices": 0,
            "metadata_success_multi_discarded_unknown": 0,
            "metadata_entries_staged": 0,
            "metadata_commit_success": 0,
            "metadata_commit_crc_mismatch": 0,
            "metadata_commit_count_mismatch": 0,
            "metadata_waiting_get_devices": 0,
            "metadata_retry_scheduled": 0,
            "command_error_unknown": 0,
            "get_devices_rejected": 0,
            "get_devices_completed": 0,
            "pending_get_devices_peak": 0,
        }
        # Set once the initial GetDevices command has been sent after connection.
        # Metadata requests are delayed until this is True to mirror the v2.7.2
        # plugin sequencing (GetDevices T+500ms, metadata T+1500ms).
        self._initial_get_devices_sent: bool = False
        # CRC of the metadata last successfully loaded from the gateway.
        # Persists across disconnect/reconnect so we can skip re-requests when
        # the gateway reports the same DeviceMetadataTableCrc (official app behaviour).
        self._last_metadata_crc: int | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        # Terminal teardown flag.  Set once in async_disconnect (unload / stale
        # supersession); prevents this instance from ever reconnecting again, so
        # an unloaded coordinator can't keep running as a "zombie" alongside its
        # replacement on the shared adapter.
        self._closed: bool = False
        self._reconnect_generation: int = 0
        self._consecutive_failures: int = 0
        self._last_lockout_clear: float = 0.0
        self._has_can_write: bool = False
        self._is_can_ble: bool = False  # CAN-only gateway — no MyRvLink AUTH/DATA services
        # Survives disconnect/reconnect — marks this entry as an IDS-CAN BLE gateway.
        self._can_ble_confirmed: bool = False
        # Set to True only after _authenticate_can_ble completes (post-CAN_READ subscribe).
        # Cleared on every disconnect so the live path in async_can_switch is suppressed
        # during the PIN-auth window on reconnect (prevents session open with no CAN_READ).
        self._can_read_subscribed: bool = False
        self._can_device_types: dict[int, int] = {}  # source_address → IDS-CAN device_type
        # NETWORK (mt=0x00) frames are broadcast by EVERY node on the IDS-CAN
        # bus, each carrying its own protocol version and in-motion-lockout
        # bits.  Track them per source so gateway-level state is a stable
        # aggregate instead of whatever frame arrived last.
        self._can_protocol_by_source: dict[int, int] = {}  # source_address → protocol version
        self._can_lockout_by_source: dict[int, int] = {}  # source_address → lockout level
        self._invalid_can_sources: set[int] = set()  # source_address values we know are invalid/ignored
        # Commands queued while CAN BLE gateway is between connections.
        # Tuple: (frame_bytes, enqueue_monotonic, device_id)
        # device_id is needed so flush can open the REMOTE_CONTROL session first.
        self._can_commands_queue: list[tuple[bytes, float, int]] = []

        # ── REMOTE_CONTROL session state (IDS-CAN-only gateways) ────────
        # Session ID 4 (0x0004) is opened with a specific relay device before
        # COMMAND frames; kept alive via 4-second heartbeats.
        self._rc_session_open: bool = False
        self._rc_session_target: int | None = None  # device_id session is open with
        self._rc_session_seed_future: asyncio.Future | None = None
        self._rc_session_key_future: asyncio.Future | None = None
        # Device a seed/key request is waiting on; answers from others are dropped.
        self._rc_session_expected_src: int | None = None
        self._rc_session_sid_bytes: bytes = bytes([self._RC_SESSION_ID_HI, self._RC_SESSION_ID_LO])
        self._rc_session_last_status_code: int | None = None
        self._rc_heartbeat_task: asyncio.Task | None = None
        self._rc_session_lock: asyncio.Lock = asyncio.Lock()
        # Devices we have opened a session on and not yet closed, with the
        # monotonic time of the last COMMAND written in that session.  This is
        # deliberately NOT cleared on disconnect: the session outlives the link,
        # so an unreleased one has to be closed after the reconnect.
        self._rc_session_dirty: dict[int, float] = {}
        # Devices whose current COMMAND was confirmed from DEVICE_STATUS.  Those
        # sessions are released as soon as the write is known to have landed,
        # instead of after the longer unconfirmed grace.
        self._rc_session_confirmed: set[int] = set()
        # Devices whose COMMAND is still inside its verification window (retry
        # included), with the number of commands currently claiming them.  The
        # janitor must not release these: the unconfirmed grace is shorter than
        # the V1 verify window, so a release there would race the confirmation
        # the session exists for.  Counted rather than flagged, because a second
        # toggle can start before the first one's window closes.
        self._rc_session_awaiting_confirmation: dict[int, int] = {}
        self._rc_janitor_task: asyncio.Task | None = None
        self._can_time_source: int | None = None
        # Source address used by official app host-side IDS-CAN requests.
        self._gateway_can_address: int = 0xFA
        self._can_local_host_claimed: bool = False
        self._can_local_host_mac: bytes = self._make_can_local_host_mac()
        self._can_local_host_identity_last_tx: float = 0.0
        self._can_ble_gateway_version: str = entry.data.get(
            CONF_ADVERTISED_GATEWAY_VERSION, "Unknown"
        )
        # CAN-only link keepalive task. Periodic lightweight discovery requests
        # keep the gateway link active during idle periods.
        self._can_keepalive_task: asyncio.Task | None = None
        # Per-cover background tasks that repeatedly send OPEN/CLOSE commands
        # until a STOP command is issued by the user.  Keyed by the "tt:dd"
        # cover key (matches self.covers) so per-cover config and task tracking
        # share one identity — device_id alone is ambiguous on multi-table
        # gateways.
        self._cover_command_tasks: dict[str, asyncio.Task] = {}
        self._cover_gen: dict[str, int] = {}  # generation per cover key, bumped on new command
        # Hold-to-run (ha_onecontrol.hold_cover): while a key is here, the running
        # repeater stops once time.monotonic() passes the deadline. Each hold call
        # extends it, like keeping the panel button pressed.
        self._cover_hold_until: dict[str, float] = {}
        self._cover_hold_direction: dict[str, int] = {}
        # Keys whose hold start is still setting up (the CAN session can take ~3.5s
        # before the repeater exists); repeats arriving meanwhile only extend.
        self._cover_hold_starting: set[str] = set()

        # ── Data freshness tracking ──────────────────────────────────
        self._last_event_time: float = 0.0  # monotonic timestamp
        # Monotonic time of the last frame actually received from the gateway
        # (unlike _last_event_time, not set by authentication).
        self._last_frame_time: float = 0.0

        # ── DTC fault deduplication ──────────────────────────────────
        self._last_dtc_codes: dict[str, int] = {}  # key → last known dtc_code

        # ── Accumulated state ─────────────────────────────────────────
        self.gateway_info: GatewayInformation | None = None
        self.rv_status: RvStatus | None = None

        # Per-device state keyed by "TT:DD" hex string
        self.relays: dict[str, RelayStatus] = {}
        self.dimmable_lights: dict[str, DimmableLight] = {}
        self.rgb_lights: dict[str, RgbLight] = {}
        self.covers: dict[str, CoverStatus] = {}
        self.hvac_zones: dict[str, HvacZone] = {}
        self.tanks: dict[str, TankLevel] = {}
        self.device_online: dict[str, DeviceOnline] = {}
        self.device_locks: dict[str, DeviceLock] = {}
        self.generators: dict[str, GeneratorStatus] = {}
        self.hour_meters: dict[str, HourMeter] = {}
        self.levelers: dict[str, LevelerStatus] = {}
        self.tank_alerts: dict[str, TankAlert] = {}
        self.rtc: RealTimeClock | None = None
        self.system_lockout_level: int | None = None

        # Metadata: friendly names per device key
        self.device_names: dict[str, str] = {}
        self._metadata_raw: dict[str, DeviceMetadata] = {}

        # Logical device identity (see entity.py).  Derived from committed
        # metadata; survives disconnects just like _metadata_raw.
        #   _identity_tables   tables whose metadata was committed in full
        #   _identity_by_key   "tt:dd" → identity token ("fn0030_00")
        #   _identity_address  identity token → current (table_id, device_id)
        #   _identity_mode     None (undecided) | "identity" | "legacy"
        self._identity_tables: set[int] = set()
        self._identity_by_key: dict[str, str] = {}
        self._identity_address: dict[str, tuple[int, int]] = {}
        self._identity_mode: str | None = None
        self._identity_wait_started: dict[int, float] = {}
        self._identity_wait_warned: set[int] = set()
        self._identity_entities_exist: bool | None = None
        # "tt:dd" → token last committed for that row; outlives invalidation
        # so a rebuilt table can be compared with its previous contents.
        self._identity_last_by_key: dict[str, str] = {}
        # token → last address it resolved to; kept across suspension so a
        # renumbering can still be reported once the table is rebuilt.
        self._identity_last_address: dict[str, tuple[int, int]] = {}
        # (platform domain, unique_id) of loaded entities that use an
        # address-based unique ID; their registry entries must not be re-keyed.
        self.live_legacy_unique_ids: set[tuple[str, str]] = set()

        # Last non-zero brightness per dimmable device (persists across off/on cycles).
        # Only updated when brightness > 0 (last known brightness restore).
        self._last_known_dimmable_brightness: dict[str, int] = {}

        # Last known RGB color (R, G, B) per device — updated only when mode > 0 (light is on).
        # Never overwritten by an off-state frame (R=0,G=0,B=0).
        self._last_known_rgb_color: dict[str, tuple[int, int, int]] = {}

        # ── HVAC debounce / pending guard / retry ─────────────────────
        # Pending command guard: suppresses stale gateway echoes during command window.
        # Pending HVAC command guard state.
        self._pending_hvac: dict[str, PendingHvacCommand] = {}
        # Command merge baseline: kept in sync with hvac_zones but only updated
        # after the pending guard passes (so suppressed echoes don't corrupt merges).
        self._hvac_zone_states: dict[str, HvacZone] = {}
        # Observed capability bitmask learned from status events.
        # Observed capability bitmask (bit0=Gas, bit1=AC, bit2=HeatPump, bit3=Fan).
        self.observed_hvac_capability: dict[str, int] = {}
        # Asyncio timer handles for setpoint retry (one per zone).
        self._hvac_retry_handles: dict[str, asyncio.TimerHandle] = {}

        # Entity platform callbacks (typed)
        self._event_callbacks: list[Callable[[Any], None]] = []

    @property
    def instance_tag(self) -> str:
        return self._instance_tag

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected and self._client is not None

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    @property
    def data_healthy(self) -> bool:
        """Return True if we've received data recently."""
        if self._last_event_time == 0.0:
            return False
        # IDS-CAN BLE gateways may disconnect after each broadcast cycle
        # and reconnect every ~5-10s.  Don't require _connected so entities stay available
        # between cycles; use a 30s staleness window instead.
        if self._can_ble_confirmed:
            return (time.monotonic() - self._last_event_time) < 30.0
        if not self._connected:
            return False
        return (time.monotonic() - self._last_event_time) < 15.0

    @property
    def is_can_ble_gateway(self) -> bool:
        """True for IDS-CAN BLE gateways that may disconnect each cycle."""
        return self._can_ble_confirmed

    @property
    def can_ble_gateway_version(self) -> str:
        """Official app gateway version selected for CAN BLE message packing."""
        return self._can_ble_gateway_version

    @property
    def can_read_subscribed(self) -> bool:
        """True while the live CAN_READ notification subscription is active."""
        return self._can_read_subscribed

    @property
    def gateway_can_address(self) -> int:
        """LocalHost source address used for IDS-CAN requests."""
        return self._gateway_can_address

    @property
    def can_local_host_mac(self) -> str:
        """Pseudo LocalHost MAC advertised on the IDS-CAN bus."""
        return self._can_local_host_mac.hex()

    @property
    def can_device_types(self) -> dict[int, int]:
        """Discovered IDS-CAN device type by source address."""
        return dict(self._can_device_types)

    @property
    def can_command_queue_size(self) -> int:
        """Number of CAN commands queued for the next reconnect window."""
        return len(self._can_commands_queue)

    @property
    def remote_control_session_open(self) -> bool:
        """True when the coordinator believes REMOTE_CONTROL session 4 is open."""
        return self._rc_session_open

    @property
    def remote_control_session_target(self) -> int | None:
        """Device address for the current REMOTE_CONTROL session, if any."""
        return self._rc_session_target

    @property
    def last_event_age(self) -> float | None:
        """Seconds since last event, or None if no events received."""
        if self._last_event_time == 0.0:
            return None
        return time.monotonic() - self._last_event_time

    def _make_can_local_host_mac(self) -> bytes:
        """Make a stable pseudo-random MAC for this HA IDS-CAN local host.

        Official CAN adapters do not reuse the BLE gateway MAC for LocalHost;
        ``CanAdapterFactory.MakeMac`` generates a random six-byte address for
        the app-side IDS-CAN adapter.  Use a stable hash so HA keeps the same
        identity across reconnects/restarts without colliding with the gateway.
        """
        seed = f"ha-onecontrol-localhost:{self.entry.entry_id}:{self.address}".encode("utf-8")
        mac = bytearray(hashlib.sha256(seed).digest()[:6])
        if all(b == 0x00 for b in mac):
            mac[0] = 0x01
        return bytes(mac)

    def device_name(self, table_id: int, device_id: int) -> str:
        """Return friendly name or fallback like 'Device 0B:05'."""
        key = _device_key(table_id, device_id)
        return self.device_names.get(key, f"Device {key.upper()}")

    # ------------------------------------------------------------------
    # Logical device identity (see entity.py)
    # ------------------------------------------------------------------

    @property
    def identity_mode(self) -> str | None:
        """How per-device entities are keyed: "identity", "legacy" or None (undecided)."""
        return self._identity_mode

    def _current_table_id(self) -> int | None:
        return self.gateway_info.table_id if self.gateway_info is not None else None

    def device_entity_ready(self, table_id: int, device_id: int) -> bool:
        """Return True once an entity for this device may be created.

        Entities are held back until the gateway's current table has complete
        metadata, so their unique IDs can be built from the device's function
        instead of its address.  A gateway that never delivers metadata falls
        back to address-based unique IDs for the rest of the session — unless
        this install already has function-based entities, in which case
        creating address-based ones would duplicate them.
        """
        if self._identity_mode == "legacy":
            return True
        if self._can_ble_confirmed:
            # IDS-CAN BLE gateways have no MyRvLink metadata; names come from
            # DEVICE_ID broadcasts and the source address is the identity.
            if self._identity_mode is None:
                self._identity_mode = "legacy"
            return True
        if table_id == 0:
            # IDS-CAN convention: no device table, so there is no metadata to
            # wait for and the entity is keyed by address.  Settle on
            # address-based IDs for the session, as the CAN BLE branch does —
            # unless this install already has function-based entities, which
            # address-based ones would duplicate.
            if self._identity_mode is None and not self._has_identity_entities():
                self._identity_mode = "legacy"
            return True

        current = self._current_table_id()
        if table_id == current and table_id in self._identity_tables:
            if self._identity_mode is None:
                self._identity_mode = "identity"
                _LOGGER.info(
                    "Per-device entities are keyed by device function (table %d)",
                    table_id,
                )
            return True

        if self._identity_mode == "identity":
            # Keep waiting for this table's metadata.  Creating entities by
            # address here is exactly what produces duplicates after the
            # gateway renumbers its devices.
            return False

        now = time.monotonic()
        started = self._identity_wait_started.setdefault(table_id, now)
        if now - started < _IDENTITY_GRACE_S:
            return False
        if self._has_identity_entities():
            if table_id not in self._identity_wait_warned:
                self._identity_wait_warned.add(table_id)
                _LOGGER.warning(
                    "Still waiting for device metadata for table %d; entities stay "
                    "unavailable until the gateway delivers it",
                    table_id,
                )
            return False
        self._identity_mode = "legacy"
        _LOGGER.warning(
            "No complete device metadata for table %d after %.0fs — "
            "falling back to address-based entity unique IDs for this session",
            table_id,
            _IDENTITY_GRACE_S,
        )
        return True

    def _has_identity_entities(self) -> bool:
        """Return True if the registry already holds function-based entities.

        Scanned once per session: this is asked for every status event while
        metadata is overdue, and the answer cannot turn from True to False
        while the integration is loaded.  (A False answer is only ever used to
        settle on address-based IDs, after which it is not asked again.)
        """
        if self._identity_entities_exist is None:
            registry = er.async_get(self.hass)
            self._identity_entities_exist = any(
                _IDENTITY_UNIQUE_ID_RE.search(entity.unique_id or "")
                for entity in er.async_entries_for_config_entry(
                    registry, self.entry.entry_id
                )
            )
        return self._identity_entities_exist

    def entity_identity(self, table_id: int, device_id: int) -> str | None:
        """Return the identity token for a device, or None to use its address."""
        if self._identity_mode != "identity":
            return None
        if table_id != self._current_table_id() or table_id not in self._identity_tables:
            return None
        return self._identity_by_key.get(_device_key(table_id, device_id))

    def identity_address(self, ident: str) -> tuple[int, int] | None:
        """Return the current (table_id, device_id) for an identity token.

        None means the device is not in the gateway's current table (it was
        removed, or its function changed); its entity is then unavailable.
        """
        return self._identity_address.get(ident)

    def _drop_identity_table(self, table_id: int) -> None:
        """Forget the identity tokens of a table whose metadata was invalidated."""
        self._identity_tables.discard(table_id)
        prefix = f"{table_id:02x}:"
        for key in [k for k in self._identity_by_key if k.startswith(prefix)]:
            del self._identity_by_key[key]

    def _suspend_identity_table(self, table_id: int) -> None:
        """Take a table's devices out of service until its metadata is rebuilt.

        Called when the gateway reports new metadata for a table we had
        loaded.  Until the new metadata is committed, any row may already hold
        a different device, so no entity may read or command through its old
        address: the tokens lose their addresses (entities become unavailable
        and refuse commands) and HVAC retries queued for the table's rows are
        cancelled.  _repoint_identities restores the addresses on commit.
        """
        self._drop_identity_table(table_id)
        for token, address in list(self._identity_address.items()):
            if address[0] == table_id:
                del self._identity_address[token]
        prefix = f"{table_id:02x}:"
        for key in [k for k in self._pending_hvac if k.startswith(prefix)]:
            del self._pending_hvac[key]
        for key in [k for k in self._hvac_retry_handles if k.startswith(prefix)]:
            self._hvac_retry_handles.pop(key).cancel()

    def _rebuild_identity_table(self, table_id: int) -> None:
        """Derive identity tokens for a table from its committed metadata.

        The token is the function name and instance.  When several devices in
        the table share both, they are numbered in device_id order ("_2", "_3").
        """
        self._drop_identity_table(table_id)
        groups: dict[tuple[int, int], list[int]] = {}
        for meta in self._metadata_raw.values():
            if meta.table_id != table_id:
                continue
            groups.setdefault(
                (meta.function_name, meta.function_instance), []
            ).append(meta.device_id)
        for (function_name, function_instance), device_ids in groups.items():
            for ordinal, device_id in enumerate(sorted(device_ids), start=1):
                token = f"fn{function_name:04x}_{function_instance:02x}"
                if ordinal > 1:
                    token = f"{token}_{ordinal}"
                self._identity_by_key[_device_key(table_id, device_id)] = token
        self._identity_tables.add(table_id)

        # A row that now holds a different device (or none) still has the
        # previous occupant's state cached under its address.  Drop it, or the
        # new occupant would show that state and platforms sweeping the caches
        # would create an entity of the previous occupant's type for it.
        prefix = f"{table_id:02x}:"
        for key in [k for k in self._identity_last_by_key if k.startswith(prefix)]:
            if self._identity_by_key.get(key) != self._identity_last_by_key[key]:
                del self._identity_last_by_key[key]
                self._forget_device_state(key)
        for key, token in self._identity_by_key.items():
            if key.startswith(prefix):
                self._identity_last_by_key[key] = token

    def _forget_device_state(self, key: str) -> None:
        """Drop everything cached for the device address *key* ("tt:dd")."""
        for store in (
            self.relays, self.dimmable_lights, self.rgb_lights, self.covers,
            self.hvac_zones, self.tanks, self.device_online, self.device_locks,
            self.generators, self.hour_meters, self.levelers, self.tank_alerts,
            self.observed_hvac_capability, self._last_dtc_codes,
            self._pending_hvac, self._hvac_zone_states,
            self._last_known_dimmable_brightness, self._last_known_rgb_color,
        ):
            store.pop(key, None)
        retry = self._hvac_retry_handles.pop(key, None)
        if retry is not None:
            # Would otherwise fire at this address, i.e. at its new occupant.
            retry.cancel()

    def _repoint_identities(self, table_id: int) -> None:
        """Point every identity token found in *table_id* at its address there.

        Tokens that are no longer in the table lose their address.  Their old
        row may belong to a different device now, so their entities must not
        keep reading or commanding it.
        """
        prefix = f"{table_id:02x}:"
        moved = 0
        present: set[str] = set()
        for key, token in self._identity_by_key.items():
            if not key.startswith(prefix):
                continue
            present.add(token)
            address = (table_id, int(key[3:], 16))
            previous = self._identity_last_address.get(token)
            self._identity_last_address[token] = address
            if self._identity_address.get(token) == address:
                continue
            self._identity_address[token] = address
            if previous is not None and previous[1] != address[1]:
                moved += 1
                _LOGGER.info(
                    "Device %s moved %02X:%02X → %02X:%02X",
                    self.device_names.get(key, token),
                    previous[0], previous[1], address[0], address[1],
                )
        is_current = table_id == self._current_table_id()
        for token, address in list(self._identity_address.items()):
            if token in present:
                continue
            # Gone from this table — or, when this is the gateway's current
            # table, still pointing into a table that is no longer in use.
            if address[0] == table_id or is_current:
                del self._identity_address[token]
                _LOGGER.info(
                    "Device %s is no longer in table %d (was %02X:%02X); "
                    "its entities are unavailable",
                    token, table_id, address[0], address[1],
                )
        if moved:
            _LOGGER.warning(
                "Gateway renumbered %d device(s) in table %d; entities follow "
                "their devices to the new addresses",
                moved,
                table_id,
            )

    def _commit_identity_table(self, table_id: int) -> None:
        """Handle a full metadata commit: refresh identities and wake platforms."""
        self._rebuild_identity_table(table_id)
        current = self._current_table_id()
        if current is None or table_id == current:
            self._repoint_identities(table_id)
        notice = MetadataCommitted(table_id=table_id)
        for cb in list(self._event_callbacks):
            try:
                cb(notice)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in event callback during metadata commit")
        self.async_set_updated_data(self._build_data())

    def register_event_callback(self, cb: Callable[[Any], None]) -> Callable[[], None]:
        """Register a callback for parsed events. Returns unsubscribe callable."""
        self._event_callbacks.append(cb)

        def _unsub() -> None:
            if cb in self._event_callbacks:
                self._event_callbacks.remove(cb)

        return _unsub

    # ------------------------------------------------------------------
    # Cover travel time + derived safety ceiling
    # ------------------------------------------------------------------

    @staticmethod
    def _clamp_travel_time(value: object) -> float:
        """Coerce *value* to a travel time and clamp it to [1, 60] seconds.

        Tolerates malformed stored values (falls back to the default) so a bad
        option can never fail setup or run the motor unbounded.
        """
        try:
            travel = float(value)
        except (TypeError, ValueError):
            travel = DEFAULT_COVER_SAFETY_TIMEOUT
        if not math.isfinite(travel):
            travel = DEFAULT_COVER_SAFETY_TIMEOUT
        return max(1.0, min(60.0, travel))

    @staticmethod
    def _parse_cover_travel_overrides(raw: object) -> dict[str, dict[str, float]]:
        """Normalise a raw ``cover_travel`` option into {"tt:dd": {"extend": s, "retract": s}}.

        Tolerates malformed shapes: non-dicts, non-numeric values, and unknown
        keys are dropped.  Callers clamp each value at the point of use.
        """
        out: dict[str, dict[str, float]] = {}
        if not isinstance(raw, dict):
            return out
        for cover_key, value in raw.items():
            if not isinstance(cover_key, str):
                continue
            entry: dict[str, float] = {}
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                # Single value applies to both directions.
                try:
                    travel = float(value)
                except (TypeError, ValueError):
                    continue
                entry = {"extend": travel, "retract": travel}
            elif isinstance(value, dict):
                for direction in ("extend", "retract"):
                    if direction in value:
                        try:
                            entry[direction] = float(value[direction])
                        except (TypeError, ValueError):
                            continue
            if entry:
                out[cover_key] = entry
        return out

    def _cover_travel_time_s(self, cover_key: str, direction: int) -> float:
        """Resolve the travel time for one cover/direction.

        Order: per-cover per-direction override → per-cover single value → the
        global fallback option.  ``direction`` is the HA logical direction
        (0x01 open/extend, 0x02 close/retract).  Clamped at the point of use.
        """
        override = self._cover_travel_overrides.get(cover_key)
        if override:
            name = "extend" if direction & 0xFF == 0x01 else "retract"
            if name in override:
                return self._clamp_travel_time(override[name])
        return self._cover_travel_fallback_s

    @staticmethod
    def _cover_safety_ceiling_s(travel: float) -> float:
        """Derive the failsafe ceiling for a given travel time.

        ``ceiling = travel + clamp(0.2 * travel, 2s, 5s)``, hard-capped at 90s.
        A flat percentage trips spuriously on short nudges (0.6s for a 3s awning)
        and overruns long slides (9s for a 45s slide); the clamp keeps the pad
        sane at both ends.
        """
        pad = max(
            COVER_CEILING_MIN_PAD_S,
            min(COVER_CEILING_MAX_PAD_S, 0.2 * travel),
        )
        return min(travel + pad, COVER_CEILING_CAP_S)


    # ------------------------------------------------------------------
    # Command sending (COBS-encoded writes to DATA_WRITE)
    # ------------------------------------------------------------------

    async def async_send_command(self, raw_command: bytes) -> None:
        """COBS-encode and write a command to the gateway."""
        if not self._client or not self._connected:
            raise BleakError("Not connected to gateway")
        encoded = cobs_encode(raw_command)
        # Also log at INFO so outgoing command bytes are visible with default logging.
        _LOGGER.debug("TX command (%d bytes raw): %s", len(raw_command), raw_command.hex())
        _LOGGER.debug("TX command (COBS encoded %d bytes): %s", len(encoded), encoded.hex())
        await self._client.write_gatt_char(DATA_WRITE_CHAR_UUID, encoded, response=False)

    def _encode_ble_v2_twenty_nine_bit(self, frame: bytes) -> bytes:
        """Encode raw extended IDS-CAN wire frame into BLE V2 TwentyNineBit format.

        BLE V2 frame layout: [0x03][can_id(4)][dlc][payload].
        """
        wire = parse_ids_can_wire_frame(frame)
        if wire is None or not wire.is_extended:
            return frame
        can_id = ((wire.message_type & 0xFF) << 24) | ((wire.source_address & 0xFF) << 16)
        can_id |= ((wire.target_address or 0) & 0xFF) << 8
        can_id |= (wire.message_data or 0) & 0xFF
        return bytes([0x03]) + can_id.to_bytes(4, "big") + bytes([wire.dlc & 0xFF]) + wire.payload

    async def _write_can_frame(self, client: BleakClient, frame: bytes, *, label: str) -> None:
        """Write IDS-CAN frame to CAN_WRITE with gateway-specific framing."""
        # Official app path writes CAN adapter frames directly to IDS CAN WRITE.
        # Keep TX as raw IDS wire frame (e.g. [dlc][id(4)][payload] for 29-bit)
        # instead of wrapping in BLE V2 0x03 format.
        _LOGGER.debug("CAN BLE: %s RAW tx=%s", label, frame.hex())
        await client.write_gatt_char(CAN_WRITE_CHAR_UUID, frame, response=False)

    def _is_can_ble_v1_gateway(self) -> bool:
        """Return True when official app would use IdsCanSessionManagerAuto."""
        return self._can_ble_gateway_version == "V1"

    def _can_command_verify_timeout(self) -> float:
        """Return relay confirmation timeout tuned by gateway family/version."""
        return (
            _CAN_COMMAND_VERIFY_TIMEOUT_V1_S
            if self._is_can_ble_v1_gateway()
            else _CAN_COMMAND_VERIFY_TIMEOUT_S
        )

    async def _wait_for_can_relay_state(self, device_id: int, state: bool, timeout: float) -> bool:
        """Wait briefly for DEVICE_STATUS feedback to reflect a relay command."""
        key = _device_key(0, device_id)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            relay = self.relays.get(key)
            if relay is not None and relay.is_on == state:
                return True
            await asyncio.sleep(_CAN_COMMAND_VERIFY_POLL_S)
        relay = self.relays.get(key)
        return relay is not None and relay.is_on == state

    async def async_can_switch(self, device_id: int, state: bool) -> None:
        """Send relay on/off via IDS-CAN COMMAND frame to CAN_WRITE.

        If the gateway is currently disconnected (normal for some IDS-CAN BLE gateways),
        the command is queued and sent at the start of the next connection window.
        """
        if self._client and self._connected and self._can_read_subscribed:
            # Claim the device BEFORE the session handshake.  The handshake
            # holds ``_rc_session_lock`` for about a second on V1 gateways, and
            # a janitor that decided to reap the previous session is queued on
            # that lock.  Claiming first means its re-check under the lock sees
            # this COMMAND and leaves the session alone, instead of sending
            # 0x45 right behind this write.
            self._claim_rc_session(device_id)
            try:
                await self._advertise_can_local_host_identity(
                    self._client, reason="pre-command", force=True
                )
                # Official command runner activates REMOTE_CONTROL first.  Even
                # for observed V1/24955 gateways, Type2 relays require explicit
                # session seed/key before accepting COMMAND frames from HA.
                session_ok = await self._ensure_remote_control_session(self._client, device_id)
                if not session_ok:
                    _LOGGER.warning(
                        "CAN BLE: relay COMMAND skipped — REMOTE_CONTROL activation failed for device=0x%02X gateway_version=%s",
                        device_id,
                        self._can_ble_gateway_version,
                    )
                    return

                # RelayBasicLatching Type2 parity: command byte goes in message_data
                # (0x01=ON, 0x00=OFF), payload is empty, source is current LocalHost.
                frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,   # COMMAND
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=0x01 if state else 0x00,
                    payload=b"",
                )
                _LOGGER.info(
                    "CAN BLE: relay COMMAND device=0x%02X src=0x%02X state=%s gateway_version=%s frame=%s",
                    device_id,
                    self._gateway_can_address,
                    "ON" if state else "OFF",
                    self._can_ble_gateway_version,
                    frame.hex(),
                )
                # Hold the session for the whole verification window, retry
                # included: the unconfirmed grace is shorter than the V1 window.
                verify_timeout = self._can_command_verify_timeout()
                # Stamp BEFORE the write: the janitor must never act on the
                # previous command's grace while this write is in flight, and a
                # fresh COMMAND clears any confirmation from the previous one.
                self._note_rc_session_command(device_id)
                await self._write_can_frame(self._client, frame, label="relay COMMAND")
                if await self._wait_for_can_relay_state(
                    device_id, state, timeout=verify_timeout
                ):
                    # The device reports the requested state, so the COMMAND
                    # landed — the session can be handed back promptly.
                    self._mark_rc_session_confirmed(device_id)
                else:
                    _LOGGER.warning(
                        "CAN BLE: relay COMMAND not confirmed from DEVICE_STATUS for device=0x%02X state=%s within %.2fs; retrying once",
                        device_id,
                        "ON" if state else "OFF",
                        verify_timeout,
                    )
                    await self._advertise_can_local_host_identity(
                        self._client, reason="pre-command-retry", force=True
                    )
                    session_ok = await self._ensure_remote_control_session(self._client, device_id)
                    if not session_ok:
                        _LOGGER.warning(
                            "CAN BLE: relay COMMAND retry skipped — REMOTE_CONTROL activation failed for device=0x%02X gateway_version=%s",
                            device_id,
                            self._can_ble_gateway_version,
                        )
                        return
                    self._note_rc_session_command(device_id)
                    await self._write_can_frame(self._client, frame, label="relay COMMAND retry")
                    if await self._wait_for_can_relay_state(
                        device_id, state, timeout=verify_timeout
                    ):
                        self._mark_rc_session_confirmed(device_id)
                    else:
                        _LOGGER.warning(
                            "CAN BLE: relay COMMAND retry still unconfirmed for device=0x%02X state=%s within %.2fs",
                            device_id,
                            "ON" if state else "OFF",
                            verify_timeout,
                        )
            except BleakError as exc:
                _LOGGER.warning("CAN BLE: relay COMMAND failed: %s", exc)
            finally:
                self._release_rc_session_claim(device_id)
        else:
            frame = compose_ids_can_extended_wire_frame(
                message_type=0x82,
                source_address=self._gateway_can_address,
                target_address=device_id,
                message_data=0x01 if state else 0x00,
                payload=b"",
            )
            _LOGGER.info(
                "CAN BLE: gateway disconnected — queuing relay COMMAND device=0x%02X state=%s and reconnecting immediately",
                device_id, "ON" if state else "OFF",
            )
            self._can_commands_queue.append((frame, time.monotonic(), device_id))
            # Cancel any pending backoff timer and connect right now so the
            # command is delivered in the next ~1-2s rather than waiting up to 5s.
            self._cancel_reconnect()
            self.hass.async_create_task(self.async_connect())

    async def async_can_cover(self, device_id: int, direction: int) -> None:
        """Send cover open/close/stop via IDS-CAN COMMAND frame to CAN_WRITE.

        ``direction`` — 0x00=Stop, 0x01=Open/Extend, 0x02=Close/Retract

        If the gateway is currently disconnected (normal for some IDS-CAN BLE gateways),
        the command is queued and sent at the start of the next connection window.
        """
        # CAN gateways are single-bus: every cover lives on table 0.
        cover_key = _device_key(0, device_id)

        # If STOP requested, cancel any ongoing repeating task and send one STOP
        if direction & 0xFF == 0x00:
            task = self._cover_command_tasks.get(cover_key)
            run_session_open = (
                task is not None
                and not task.done()
                and self._cover_link_ready()
                and self._cover_session_ready(device_id)
            )
            self._cancel_cover_task(cover_key)
            # Bump the generation as well: a repeater that outlives the cancel
            # (e.g. one parked in a shielded await) then exits instead of
            # resending a direction behind the STOP.
            self._cover_gen[cover_key] = self._cover_gen.get(cover_key, 0) + 1
            if run_session_open:
                # Stop a running cover on the session its run already holds.
                # Opening a second session just for the STOP left that one open
                # until the idle janitor closed it, and on V1 gateways the next
                # press then got seed BUSY and fell back to the auto-session
                # wrapper, which the device dropped (0x0F) moments later —
                # a slow start and a ~1 s pause. This write is submitted before
                # the cancelled repeater runs its finally, which then releases
                # the session behind it.
                frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=0x00,
                    payload=b"",
                )
                _LOGGER.info(
                    "CAN BLE: cover STOP device=0x%02X on the running session frame=%s",
                    device_id,
                    frame.hex(),
                )
                try:
                    self._note_rc_session_command(device_id)
                    await self._write_can_frame(self._client, frame, label="cover STOP (user)")
                except Exception as exc:
                    _LOGGER.warning("CAN BLE: cover STOP failed: %s", exc)
                return
            if self._client and self._connected and self._can_read_subscribed:
                # Stop also requires an active REMOTE_CONTROL session before the
                # motor controller accepts the frame.
                await self._advertise_can_local_host_identity(
                    self._client, reason="pre-cover-stop", force=True
                )
                if not await self._ensure_remote_control_session(self._client, device_id):
                    _LOGGER.error(
                        "CAN BLE: cover STOP DROPPED — REMOTE_CONTROL activation failed for device=0x%02X; "
                        "the repeater is cancelled so the watchdog will de-energize the motor, but the stop "
                        "frame was not sent",
                        device_id,
                    )
                    return
                frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=0x00,
                    payload=b"",
                )
                _LOGGER.info(
                    "CAN BLE: cover STOP device=0x%02X src=0x%02X frame=%s",
                    device_id,
                    self._gateway_can_address,
                    frame.hex(),
                )
                try:
                    self._note_rc_session_command(device_id)
                    await self._write_can_frame(self._client, frame, label="cover COMMAND")
                except BleakError as exc:
                    _LOGGER.warning("CAN BLE: cover STOP failed: %s", exc)
                # Release this STOP-only session now rather than after the
                # janitor's idle period, so a press right after a stop can open
                # its own session without the device answering BUSY.
                self.hass.async_create_background_task(
                    self._async_close_remote_control_session(device_id, "cover stopped"),
                    name=f"ha_onecontrol_rc_close_{device_id:02x}",
                )
            else:
                # Gateway disconnected: queue a single STOP so it is flushed when
                # the gateway reconnects.
                frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=0x00,
                    payload=b"",
                )
                _LOGGER.info(
                    "CAN BLE: gateway disconnected — queuing cover STOP device=0x%02X",
                    device_id,
                )
                self._can_commands_queue.append((frame, time.monotonic(), device_id))
                self._cancel_reconnect()
                self.hass.async_create_task(self.async_connect())
            return

        # OPEN / CLOSE: the awning/slide are MomentaryHBridgeType2 (33) motors
        # that only run while the command is actively HELD — like the physical
        # panel button. A single COMMAND frame energizes the H-bridge for ~1s
        # before the controller de-energizes it, so we repeat the direction
        # COMMAND every _COVER_COMMAND_REPEAT_S while the cover is
        # opening/closing; STOP bumps the generation. The REMOTE_CONTROL session
        # (kept alive by _rc_session_heartbeat) must be active for COMMAND
        # frames to be accepted at all.
        if direction & 0xFF in (0x01, 0x02):
            # Remap HA logical direction to the IDS-CAN COMMAND_MODE byte:
            #   0x01 (open)  -> 0x01 FORWARD/EXTEND
            #   0x02 (close) -> 0x02 REVERSE/RETRACT
            can_direction = _CAN_HBRIDGE_DIRECTION_BYTE.get(direction & 0xFF, direction & 0xFF)

            # Bump generation so any existing repeater for this cover exits.
            gen = self._cover_gen.get(cover_key, 0) + 1
            self._cover_gen[cover_key] = gen

            if not (self._client and self._connected and self._can_read_subscribed):
                frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=can_direction,
                    payload=b"",
                )
                direction_name = {0x01: "FORWARD/EXTEND", 0x02: "REVERSE/RETRACT"}.get(can_direction, "UNKNOWN")
                _LOGGER.info(
                    "CAN BLE: gateway disconnected — queuing cover COMMAND device=0x%02X direction=%s and reconnecting immediately",
                    device_id, direction_name,
                )
                self._can_commands_queue.append((frame, time.monotonic(), device_id))
                self._cancel_reconnect()
                self.hass.async_create_task(self.async_connect())
                return

            # Establish the REMOTE_CONTROL session first: the awning/slide motor
            # controller ignores COMMAND frames without an active session.
            await self._advertise_can_local_host_identity(
                self._client, reason="pre-cover-command", force=True
            )
            session_ok = await self._ensure_remote_control_session(self._client, device_id)
            if not session_ok:
                _LOGGER.warning(
                    "CAN BLE: cover COMMAND skipped — REMOTE_CONTROL activation failed for device=0x%02X gateway_version=%s",
                    device_id,
                    self._can_ble_gateway_version,
                )
                return

            # Hold-to-run (momentary H-bridge): repeat the direction COMMAND every
            # _COVER_COMMAND_REPEAT_S for one travel-time window; STOP bumps the
            # generation to take over. The REMOTE_CONTROL session heartbeat
            # (_rc_session_heartbeat) keeps the session alive throughout.
            task = self.hass.async_create_background_task(
                self._cover_command_repeater(cover_key, device_id, can_direction, gen),
                name=f"ha_onecontrol_cover_{device_id:02x}",
            )
            self._cover_command_tasks[cover_key] = task
            _LOGGER.info(
                "CAN BLE: STARTED cover repeater key=%s device=0x%02X direction=0x%02X gen=%d",
                cover_key, device_id, can_direction, gen,
            )
            return
        else:
            frame = compose_ids_can_extended_wire_frame(
                message_type=0x82,
                source_address=self._gateway_can_address,
                target_address=device_id,
                message_data=direction & 0xFF,
                payload=b"",
            )
            direction_name = {0x00: "STOP", 0x01: "OPEN", 0x02: "CLOSE"}.get(direction, "UNKNOWN")
            _LOGGER.info(
                "CAN BLE: gateway disconnected — queuing cover COMMAND device=0x%02X direction=%s and reconnecting immediately",
                device_id, direction_name,
            )
            self._can_commands_queue.append((frame, time.monotonic(), device_id))
            # Cancel any pending backoff timer and connect right now so the
            # command is delivered in the next ~1-2s rather than waiting up to 5s.
            self._cancel_reconnect()
            self.hass.async_create_task(self.async_connect())

    def _cover_link_ready(self) -> bool:
        """True when the CAN link is up far enough to accept a COMMAND frame."""
        return bool(self._client and self._connected and self._can_read_subscribed)

    def _cover_session_ready(self, device_id: int) -> bool:
        """True when a REMOTE_CONTROL session is open for *device_id*."""
        return bool(self._rc_session_open and self._rc_session_target == device_id)

    async def _can_cover_send_command(self, device_id: int, direction: int) -> bool:
        """Write one cover COMMAND frame; return True if it went out.

        Never raises: a failed write is retried by the repeaters, which are
        bounded from outside, so an exception here would only lose the retry.
        """
        frame = compose_ids_can_extended_wire_frame(
            message_type=0x82,
            source_address=self._gateway_can_address,
            target_address=device_id,
            message_data=direction & 0xFF,
            payload=b"",
        )
        try:
            # Stamp the session BEFORE the write: the janitor must never see a
            # stale grace period (from the previous COMMAND) while this write is
            # in flight, or it can close the session out from under it.
            self._note_rc_session_command(device_id)
            await self._write_can_frame(self._client, frame, label="cover COMMAND")
            return True
        except Exception as exc:
            _LOGGER.warning("CAN BLE: cover repeater write failed: %s", exc)
            return False

    async def _can_cover_stop(self, device_id: int, label: str) -> bool:
        """Send a single CAN STOP frame; return True if written.

        Used by the repeaters (travel-complete, safety-ceiling, and the failsafe
        ``finally``).  The user-STOP path in ``async_can_cover`` keeps its own
        session-ensure logic and does not go through here.
        """
        if not self._cover_link_ready():
            _LOGGER.debug("CAN BLE: cover STOP (%s) skipped — not connected", label)
            return False
        frame = compose_ids_can_extended_wire_frame(
            message_type=0x82,
            source_address=self._gateway_can_address,
            target_address=device_id,
            message_data=0x00,
            payload=b"",
        )
        try:
            await self._write_can_frame(self._client, frame, label=f"cover STOP ({label})")
            return True
        except Exception as exc:
            _LOGGER.warning("CAN BLE: cover STOP (%s) failed: %s", label, exc)
            return False

    async def _can_cover_stop_bounded(self, device_id: int, label: str) -> bool:
        """Send a STOP frame with a hard time bound.

        Every caller of this runs on a path where something has already failed,
        possibly a hung BLE write.  An unbounded await here would stall in the
        same way and stop the ``finally`` teardown (session release, task
        cleanup) from ever running, so the failsafe itself gets a ceiling.
        """
        try:
            async with asyncio.timeout(COVER_STOP_TIMEOUT_S):
                return await self._can_cover_stop(device_id, label=label)
        except TimeoutError:
            _LOGGER.warning(
                "CAN BLE: cover STOP (%s) did not complete within %.1fs",
                label, COVER_STOP_TIMEOUT_S,
            )
            return False

    async def _cover_command_repeater(self, cover_key: str, device_id: int, direction: int, gen: int) -> None:
        """Hold a cover direction for one travel-time window.

        ``direction`` is the IDS-CAN COMMAND_MODE byte (0x01 FORWARD/EXTEND or
        0x02 REVERSE/RETRACT) — already remapped from HA logical direction.

        Two phases, each bounded from OUTSIDE its loop via ``asyncio.timeout``
        so a wedged loop or a reconnect-spin still force-stops the motor:

        1. **Start** — wait for the link and the REMOTE_CONTROL session, then
           write the first COMMAND.  Opening the session takes anything from
           under a second to ~3.5s on this gateway, so this phase gets its own
           bound and the time it takes is NOT charged against the travel time.
        2. **Travel** — resend the COMMAND every ``_COVER_COMMAND_REPEAT_S``
           until the travel time has elapsed *since the first COMMAND written*,
           then STOP.  The ceiling is armed at that first COMMAND, so it bounds
           the movement itself rather than press-to-stop setup.

        A newer command bumps the generation and takes over (exit without STOP —
        it now owns the motor); a user STOP cancels the task and sends its own.
        """
        direction_name = {0x01: "FORWARD/EXTEND", 0x02: "REVERSE/RETRACT"}.get(direction & 0xFF, "UNKNOWN")
        travel = self._cover_travel_time_s(cover_key, direction & 0xFF)
        # Hold-to-run: runs while held (the hold is the dead-man control), so the
        # travel time doesn't end it — stopping and restarting mid-hold would
        # pause the motor while a new session opens. Only the hold cap applies.
        hold_mode = cover_key in getattr(self, "_cover_hold_until", {})
        ceiling = COVER_HOLD_MAX_S if hold_mode else self._cover_safety_ceiling_s(travel)
        started: float | None = None
        handed_off = False  # a newer command now owns the motor
        stop_sent = False
        try:
            # Phase 1 — get the motor started.  Bounded separately from travel.
            try:
                async with asyncio.timeout(COVER_START_TIMEOUT_S):
                    while started is None:
                        if self._cover_hold_expired(cover_key):
                            _LOGGER.info(
                                "CAN BLE: cover hold released before the motor started key=%s — stopping",
                                cover_key,
                            )
                            await self._can_cover_stop_bounded(device_id, label="hold-released")
                            self._clear_cover_hold(cover_key)
                            stop_sent = True
                            return
                        if self._cover_gen.get(cover_key, 0) != gen:
                            _LOGGER.debug("Cover repeater EXIT key=%s gen=%d (current=%d)", cover_key, gen, self._cover_gen.get(cover_key, 0))
                            handed_off = True
                            return
                        if not self._cover_link_ready():
                            _LOGGER.debug("Cover repeater WAITING for reconnect (key=%s)", cover_key)
                            await asyncio.sleep(0.5)
                            continue
                        # Re-establish the session after a disconnect (quick version).
                        if not self._cover_session_ready(device_id):
                            if not await self._ensure_remote_control_session(self._client, device_id):
                                await asyncio.sleep(0.5)
                                continue
                        if self._cover_hold_expired(cover_key):
                            # Released while the session was being set up.
                            continue
                        _LOGGER.debug(
                            "CAN BLE: cover repeater TX device=0x%02X direction=%s",
                            device_id,
                            direction_name,
                        )
                        if not await self._can_cover_send_command(device_id, direction):
                            await asyncio.sleep(_COVER_COMMAND_REPEAT_S)
                            continue
                        # The motor is now energised: start the travel clock.
                        started = time.monotonic()
                        _LOGGER.debug(
                            "CAN BLE: cover motor started key=%s direction=%s travel=%.1fs ceiling=%.1fs",
                            cover_key, direction_name, travel, ceiling,
                        )
            except TimeoutError:
                _LOGGER.warning(
                    "CAN BLE: cover never started within %.1fs key=%s direction=%s — force-stopping",
                    COVER_START_TIMEOUT_S, cover_key, direction_name,
                )
                await self._can_cover_stop_bounded(device_id, label="start-timeout")
                stop_sent = True
                return

            if started is None:  # defensive: unreachable, phase 1 only ends via return
                return

            # Phase 2 — hold the direction for the travel time.  The ceiling was
            # derived from that travel time and is armed here, at the first
            # COMMAND, so it bounds the movement.
            async with asyncio.timeout(ceiling):
                while True:
                    # Exit if a newer command bumped the generation.
                    if self._cover_gen.get(cover_key, 0) != gen:
                        _LOGGER.debug("Cover repeater EXIT key=%s gen=%d (current=%d)", cover_key, gen, self._cover_gen.get(cover_key, 0))
                        handed_off = True
                        return
                    # Hold-to-run: the hold calls stopped arriving (or hold mode was cleared).
                    if self._cover_hold_expired(cover_key) or (
                        hold_mode and cover_key not in self._cover_hold_until
                    ):
                        _LOGGER.info(
                            "CAN BLE: cover hold released key=%s direction=%s after %.1fs — sending STOP",
                            cover_key, direction_name, time.monotonic() - started,
                        )
                        await self._can_cover_stop_bounded(device_id, label="hold-released")
                        self._clear_cover_hold(cover_key)
                        stop_sent = True
                        return
                    # Normal end of travel: send STOP and stop repeating.
                    if not hold_mode and time.monotonic() - started >= travel:
                        _LOGGER.info(
                            "CAN BLE: cover travel complete key=%s direction=%s after %.1fs — sending STOP",
                            cover_key, direction_name, time.monotonic() - started,
                        )
                        await self._can_cover_stop_bounded(device_id, label="travel-complete")
                        stop_sent = True
                        return
                    if not self._cover_link_ready():
                        _LOGGER.debug("Cover repeater WAITING for reconnect (key=%s)", cover_key)
                        await asyncio.sleep(0.5)
                        continue
                    if not self._cover_session_ready(device_id):
                        if not await self._ensure_remote_control_session(self._client, device_id):
                            await asyncio.sleep(0.5)
                            continue
                    _LOGGER.debug(
                        "CAN BLE: cover repeater TX device=0x%02X direction=%s",
                        device_id,
                        direction_name,
                    )
                    await self._can_cover_send_command(device_id, direction)
                    await asyncio.sleep(_COVER_COMMAND_REPEAT_S)
        except TimeoutError:
            # The derived safety ceiling fired — the loop failed to stop normally.
            _LOGGER.warning(
                "CAN BLE: cover safety ceiling (%.1fs) exceeded key=%s direction=%s — force-stopping",
                ceiling, cover_key, direction_name,
            )
            await self._can_cover_stop_bounded(device_id, label="safety-ceiling")
            stop_sent = True
        finally:
            # Failsafe: on any other abnormal exit (an unhandled exception), and
            # provided a newer command did not take over and we were not
            # cancelled (the user-STOP path already sent its own frame), force a
            # final STOP.  Idempotent, so it never fights a real command.
            if not handed_off and not stop_sent and not asyncio.current_task().cancelling():
                try:
                    await self._can_cover_stop_bounded(device_id, label="repeater-finally")
                except Exception as exc:
                    _LOGGER.debug("CAN BLE: final STOP failed for key=%s: %s", cover_key, exc)
            # Ensure task is removed from tracking map when it finishes.
            try:
                if cover_key in self._cover_command_tasks and self._cover_command_tasks[cover_key] is asyncio.current_task():
                    del self._cover_command_tasks[cover_key]
                    self._clear_cover_hold(cover_key)
            except Exception:
                pass
            # Hand the device back to the physical panel.  Scheduled rather than
            # awaited: this runs on the cancellation path too, where awaiting
            # here would be interrupted before the frame went out.
            #
            # Skipped on a hand-off: a newer command for the same cover took
            # over the motor and its repeater is using the session we would be
            # closing, so releasing here would force it to re-open (up to ~3.5s
            # of movement) — and a close landing mid-command is what the 0x0E
            # terminations look like.
            if not handed_off:
                self.hass.async_create_background_task(
                    self._async_close_remote_control_session(
                        device_id, "cover movement finished"
                    ),
                    name=f"ha_onecontrol_rc_close_{device_id:02x}",
                )

    async def _hbridge_cover_send(self, table_id: int, device_id: int, direction: int) -> bool:
        """Send one H-Bridge ACTION command; return True if it went out."""
        try:
            await self.async_send_command(
                self._cmd.build_action_hbridge(table_id, device_id, direction & 0xFF)
            )
            return True
        except Exception as exc:
            _LOGGER.warning("H-Bridge repeater failed to send cmd: %s", exc)
            return False

    async def _hbridge_cover_stop_bounded(self, table_id: int, device_id: int, label: str) -> bool:
        """Send the H-Bridge STOP with a hard time bound (see the CAN path)."""
        if not (self._client and self._connected):
            _LOGGER.debug("H-Bridge: cover STOP (%s) skipped — not connected", label)
            return False
        try:
            async with asyncio.timeout(COVER_STOP_TIMEOUT_S):
                await self.async_send_command(
                    self._cmd.build_action_hbridge(table_id, device_id, 0x00)
                )
                return True
        except TimeoutError:
            _LOGGER.warning(
                "H-Bridge: cover STOP (%s) did not complete within %.1fs",
                label, COVER_STOP_TIMEOUT_S,
            )
            return False
        except Exception as exc:
            _LOGGER.warning("H-Bridge: cover STOP (%s) failed: %s", label, exc)
            return False

    async def _hbridge_cover_repeater(self, cover_key: str, table_id: int, device_id: int, direction: int) -> None:
        """Background loop that repeatedly sends H-Bridge ACTION commands.

        Used for non-CAN BLE gateways where H-Bridge ACTION must be resent
        while the virtual "button" is held.  Mirrors the CAN repeater: the
        travel clock starts at the first command written (not at the press),
        the get-started phase has its own bound, and the derived safety ceiling
        is enforced outside the loop via ``asyncio.timeout`` with a bounded
        failsafe STOP in ``finally``.
        """
        direction_name = {0x01: "EXTEND", 0x02: "RETRACT"}.get(direction & 0xFF, "UNKNOWN")
        travel = self._cover_travel_time_s(cover_key, direction & 0xFF)
        # Hold-to-run ignores the travel time (see _cover_command_repeater).
        hold_mode = cover_key in getattr(self, "_cover_hold_until", {})
        ceiling = COVER_HOLD_MAX_S if hold_mode else self._cover_safety_ceiling_s(travel)
        started: float | None = None
        stop_sent = False
        try:
            # Phase 1 — get the motor started (bounded separately from travel).
            try:
                async with asyncio.timeout(COVER_START_TIMEOUT_S):
                    while started is None:
                        if self._cover_hold_expired(cover_key):
                            _LOGGER.info(
                                "H-Bridge: cover hold released before the motor started key=%s — stopping",
                                cover_key,
                            )
                            await self._hbridge_cover_stop_bounded(table_id, device_id, label="hold-released")
                            self._clear_cover_hold(cover_key)
                            stop_sent = True
                            return
                        if not (self._client and self._connected):
                            _LOGGER.debug("H-Bridge repeater waiting for reconnect (device=0x%02X)", device_id)
                            await asyncio.sleep(0.5)
                            continue
                        _LOGGER.debug("H-Bridge repeater tx table=%d device=0x%02X direction=0x%02X", table_id, device_id, direction & 0xFF)
                        if not await self._hbridge_cover_send(table_id, device_id, direction):
                            await asyncio.sleep(_COVER_COMMAND_REPEAT_S)
                            continue
                        started = time.monotonic()
            except TimeoutError:
                _LOGGER.warning(
                    "H-Bridge: cover never started within %.1fs key=%s direction=%s — force-stopping",
                    COVER_START_TIMEOUT_S, cover_key, direction_name,
                )
                await self._hbridge_cover_stop_bounded(table_id, device_id, label="start-timeout")
                stop_sent = True
                return

            if started is None:  # defensive: unreachable, phase 1 only ends via return
                return

            # Phase 2 — hold the direction for the travel time.
            async with asyncio.timeout(ceiling):
                while True:
                    if self._cover_hold_expired(cover_key) or (
                        hold_mode and cover_key not in self._cover_hold_until
                    ):
                        _LOGGER.info(
                            "H-Bridge: cover hold released key=%s direction=%s after %.1fs — sending STOP",
                            cover_key, direction_name, time.monotonic() - started,
                        )
                        await self._hbridge_cover_stop_bounded(table_id, device_id, label="hold-released")
                        self._clear_cover_hold(cover_key)
                        stop_sent = True
                        return
                    if not hold_mode and time.monotonic() - started >= travel:
                        _LOGGER.info(
                            "H-Bridge: cover travel complete key=%s direction=%s after %.1fs — sending STOP",
                            cover_key, direction_name, time.monotonic() - started,
                        )
                        await self._hbridge_cover_stop_bounded(table_id, device_id, label="travel-complete")
                        stop_sent = True
                        return
                    if not (self._client and self._connected):
                        _LOGGER.debug("H-Bridge repeater waiting for reconnect (device=0x%02X)", device_id)
                        await asyncio.sleep(0.5)
                        continue
                    _LOGGER.debug("H-Bridge repeater tx table=%d device=0x%02X direction=0x%02X", table_id, device_id, direction & 0xFF)
                    await self._hbridge_cover_send(table_id, device_id, direction)
                    await asyncio.sleep(_COVER_COMMAND_REPEAT_S)
        except TimeoutError:
            _LOGGER.warning(
                "H-Bridge: cover safety ceiling (%.1fs) exceeded key=%s direction=%s — force-stopping",
                ceiling, cover_key, direction_name,
            )
            await self._hbridge_cover_stop_bounded(table_id, device_id, label="safety-ceiling")
            stop_sent = True
        finally:
            if not stop_sent and not asyncio.current_task().cancelling():
                try:
                    await self._hbridge_cover_stop_bounded(table_id, device_id, label="repeater-finally")
                except Exception as exc:
                    _LOGGER.debug("H-Bridge: final STOP failed for key=%s: %s", cover_key, exc)
            try:
                if cover_key in self._cover_command_tasks and self._cover_command_tasks[cover_key] is asyncio.current_task():
                    del self._cover_command_tasks[cover_key]
                    self._clear_cover_hold(cover_key)
            except Exception:
                pass

    def _cover_hold_expired(self, cover_key: str) -> bool:
        """True when this cover runs in hold mode and its hold window has lapsed."""
        hold_until = getattr(self, "_cover_hold_until", {}).get(cover_key)
        return hold_until is not None and time.monotonic() >= hold_until

    def _clear_cover_hold(self, cover_key: str) -> None:
        getattr(self, "_cover_hold_until", {}).pop(cover_key, None)
        getattr(self, "_cover_hold_direction", {}).pop(cover_key, None)

    def _cover_key_for(self, table_id: int, device_id: int) -> str:
        """Cover key as the repeaters use it (CAN gateways are single-bus: table 0)."""
        return _device_key(0, device_id) if self._is_can_ble else _device_key(table_id, device_id)

    async def async_cover_hold(
        self, table_id: int, device_id: int, direction: int, window_s: float
    ) -> None:
        """Run a cover only while this keeps being called (hold-to-run).

        ``direction`` — 0x01 open/extend, 0x02 close/retract. The first call
        starts the motor like a normal open/close; each call (re)arms a
        ``window_s`` deadline, and the repeater sends STOP once it lapses. Calls
        in the same direction while the cover runs in hold mode only push the
        deadline out, so the motor keeps running smoothly. Made for Home
        Assistant 2026.12's "Button held" trigger repeating at an interval: when
        the button is released (or a repeat is lost) the calls stop and so does
        the motor, as with the physical panel. The travel time does not end a
        hold (stopping mid-hold would pause the motor while a new session
        opens); ``COVER_HOLD_MAX_S`` caps it instead.
        """
        cover_key = self._cover_key_for(table_id, device_id)
        deadline = time.monotonic() + window_s
        task = self._cover_command_tasks.get(cover_key)
        same_hold = (
            cover_key in self._cover_hold_until
            and self._cover_hold_direction.get(cover_key) == direction
        )
        if same_hold and (
            cover_key in self._cover_hold_starting
            or (task is not None and not task.done())
        ):
            self._cover_hold_until[cover_key] = deadline
            return
        self._cover_hold_until[cover_key] = deadline
        self._cover_hold_direction[cover_key] = direction
        _LOGGER.info(
            "Cover hold %s key=%s window=%.1fs",
            "OPEN" if direction == 0x01 else "CLOSE", cover_key, window_s,
        )
        self._cover_hold_starting.add(cover_key)
        try:
            await self.async_cover(table_id, device_id, direction, hold=True)
        finally:
            self._cover_hold_starting.discard(cover_key)

    def _cancel_cover_task(self, cover_key: str) -> None:
        """Cancel and remove any repeating cover task for *cover_key*."""
        task = self._cover_command_tasks.pop(cover_key, None)
        if task is not None and not task.done():
            try:
                task.cancel()
                _LOGGER.debug("Cancelled cover repeater task for key=%s", cover_key)
            except Exception:
                _LOGGER.debug("Failed to cancel cover repeater task for key=%s", cover_key)

    async def async_switch(
        self, table_id: int, device_id: int, state: bool
    ) -> None:
        """Send a switch on/off command."""
        if self._is_can_ble:
            await self.async_can_switch(device_id, state)
            return
        cmd = self._cmd.build_action_switch(table_id, state, [device_id])
        await self.async_send_command(cmd)

    async def async_cover(
        self, table_id: int, device_id: int, direction: int, hold: bool = False
    ) -> None:
        """Send a cover open/close/stop command.

        ``direction`` — 0x00=Stop, 0x01=Open/Extend, 0x02=Close/Retract.
        ``hold`` is set only by :meth:`async_cover_hold`; any other command
        (a normal open/close, or stop) leaves hold mode.
        """
        if not hold:
            self._clear_cover_hold(self._cover_key_for(table_id, device_id))
        _LOGGER.debug("COVER async_cover device=0x%02X dir=0x%02X connected=%s", device_id, direction, self._connected)
        if self._is_can_ble:
            await self.async_can_cover(device_id, direction)
            return

        cover_key = _device_key(table_id, device_id)

        # Non-CAN H-Bridge path: implement repeating OPEN/CLOSE until STOP
        # so the HA button behaves like a held button.
        if direction & 0xFF == 0x00:
            # STOP: cancel any repeating hbridge task and send one STOP
            self._cancel_cover_task(cover_key)
            cmd = self._cmd.build_action_hbridge(table_id, device_id, 0x00)
            _LOGGER.info(
                "H-Bridge STOP table=%d device=0x%02X cmd=%s",
                table_id,
                device_id,
                cmd.hex(),
            )
            try:
                await self.async_send_command(cmd)
            except Exception as exc:
                _LOGGER.warning("H-Bridge STOP failed: %s", exc)
            return

        if direction & 0xFF in (0x01, 0x02):
            # Start repeating H-Bridge commands while connected
            self._cancel_cover_task(cover_key)
            if not (self._client and self._connected):
                _LOGGER.info("H-Bridge gateway disconnected — ignoring cover command table=%d device=0x%02X", table_id, device_id)
                return
            task = self.hass.async_create_background_task(
                self._hbridge_cover_repeater(cover_key, table_id, device_id, direction & 0xFF),
                name=f"ha_onecontrol_hbridge_cover_{device_id:02x}",
            )
            self._cover_command_tasks[cover_key] = task
            _LOGGER.info("H-Bridge: started repeating cover %s for device=0x%02X", "OPEN" if direction & 0xFF == 0x01 else "CLOSE", device_id)
            return

    async def async_set_dimmable(
        self, table_id: int, device_id: int, brightness: int
    ) -> None:
        """Send a dimmable light brightness command."""
        cmd = self._cmd.build_action_dimmable(table_id, device_id, brightness)
        await self.async_send_command(cmd)

    async def async_set_dimmable_effect(
        self,
        table_id: int,
        device_id: int,
        mode: int = 0x02,
        brightness: int = 255,
        duration: int = 0,
        cycle_time1: int = 1055,
        cycle_time2: int = 1055,
    ) -> None:
        """Send a dimmable light effect command (blink/swell)."""
        cmd = self._cmd.build_action_dimmable_effect(
            table_id, device_id, mode, brightness, duration, cycle_time1, cycle_time2,
        )
        await self.async_send_command(cmd)

    async def async_set_hvac(
        self,
        table_id: int,
        device_id: int,
        heat_mode: int = 0,
        heat_source: int = 0,
        fan_mode: int = 0,
        low_trip_f: int = 65,
        high_trip_f: int = 78,
        is_setpoint_change: bool = False,
        is_preset_change: bool = False,
    ) -> None:
        """Send an HVAC command and register a pending command guard."""
        cmd = self._cmd.build_action_hvac(
            table_id, device_id, heat_mode, heat_source, fan_mode, low_trip_f, high_trip_f
        )
        await self.async_send_command(cmd)

        key = _device_key(table_id, device_id)
        self._pending_hvac[key] = PendingHvacCommand(
            table_id=table_id,
            device_id=device_id,
            heat_mode=heat_mode,
            heat_source=heat_source,
            fan_mode=fan_mode,
            low_trip_f=low_trip_f,
            high_trip_f=high_trip_f,
            is_setpoint_change=is_setpoint_change,
            is_preset_change=is_preset_change,
            sent_at=time.monotonic(),
        )
        if is_setpoint_change:
            self._schedule_setpoint_retry(key)

    def _is_startup_bootstrap_active(self, table_id: int | None = None) -> bool:
        """Return True while the serialized startup query flow is active."""
        if self._startup_bootstrap_task is None or self._startup_bootstrap_task.done():
            return False
        if table_id is None:
            return True
        return self._startup_bootstrap_table_id == table_id

    def _resolve_bootstrap_waiter(self, kind: str, table_id: int, result: str) -> None:
        """Resolve a bootstrap waiter for a specific query class/table pair."""
        waiter = self._bootstrap_waiters.pop((kind, table_id), None)
        if waiter is not None and not waiter.done():
            waiter.set_result(result)

    def _cancel_startup_bootstrap(self) -> None:
        """Cancel any active startup bootstrap and fail outstanding waiters."""
        if self._startup_bootstrap_task and not self._startup_bootstrap_task.done():
            self._startup_bootstrap_task.cancel()
        self._startup_bootstrap_task = None
        self._startup_bootstrap_table_id = None
        for waiter in self._bootstrap_waiters.values():
            if not waiter.done():
                waiter.cancel()
        self._bootstrap_waiters.clear()

    def _ensure_startup_bootstrap(self, table_id: int) -> None:
        """Start or reuse the serialized startup bootstrap for a table."""
        if table_id == 0 or not self._connected or not self._authenticated:
            return
        if table_id in self._metadata_loaded_tables:
            self._start_heartbeat()
            return
        if self._is_startup_bootstrap_active(table_id):
            return
        if self._startup_bootstrap_task and not self._startup_bootstrap_task.done():
            self._cancel_startup_bootstrap()
        self._startup_bootstrap_table_id = table_id
        self._startup_bootstrap_task = self.hass.async_create_task(
            self._bootstrap_table_queries(table_id)
        )

    async def _send_get_devices_request(self, table_id: int) -> int:
        """Send GetDevices for a specific table and track the pending cmdId."""
        cmd = self._cmd.build_get_devices(table_id)
        cmd_id = int.from_bytes(cmd[0:2], "little")
        self._pending_get_devices_cmdids[cmd_id] = table_id
        if len(self._pending_get_devices_cmdids) > _MAX_PENDING_GET_DEVICES_CMDIDS:
            self._pending_get_devices_cmdids.pop(next(iter(self._pending_get_devices_cmdids)))
        self._cmd_correlation_stats["pending_get_devices_peak"] = max(
            self._cmd_correlation_stats["pending_get_devices_peak"],
            len(self._pending_get_devices_cmdids),
        )
        await self.async_send_command(cmd)
        return cmd_id

    async def _send_query_and_wait(self, kind: str, table_id: int) -> str:
        """Send a bootstrap query and wait for its completion or rejection."""
        waiter_key = (kind, table_id)
        existing_waiter = self._bootstrap_waiters.get(waiter_key)
        if existing_waiter is not None and not existing_waiter.done():
            return await asyncio.wait_for(
                asyncio.shield(existing_waiter),
                timeout=_STARTUP_BOOTSTRAP_WAIT_SECONDS,
            )

        waiter = asyncio.get_running_loop().create_future()
        self._bootstrap_waiters[waiter_key] = waiter
        try:
            if kind == "get_devices":
                cmd_id = await self._send_get_devices_request(table_id)
                self._initial_get_devices_sent = True
                _LOGGER.debug(
                    "Startup GetDevices sent for table %d (cmdId=%d)",
                    table_id,
                    cmd_id,
                )
            else:
                await self._send_metadata_request(table_id)
            return await asyncio.wait_for(
                asyncio.shield(waiter),
                timeout=_STARTUP_BOOTSTRAP_WAIT_SECONDS,
            )
        except asyncio.TimeoutError:
            self._bootstrap_waiters.pop(waiter_key, None)
            return "timeout"
        except Exception:
            self._bootstrap_waiters.pop(waiter_key, None)
            raise

    async def _bootstrap_table_queries(self, table_id: int) -> None:
        """Serialize startup GetDevices/metadata queries before heartbeat.

        Retries indefinitely with exponential backoff (capped at
        _STARTUP_BOOTSTRAP_MAX_BACKOFF_SECONDS) until metadata loads
        successfully, the connection drops, or
        _STARTUP_BOOTSTRAP_TIMEOUT_SECONDS elapses.  This covers gateways
        that need many minutes to fully boot after a power cycle — during
        that window the command processor returns 0x0f on every request.
        """
        deadline = time.monotonic() + _STARTUP_BOOTSTRAP_TIMEOUT_SECONDS
        backoff = _STARTUP_BOOTSTRAP_BACKOFF_SECONDS
        attempt = 0
        try:
            if table_id in self._metadata_loaded_tables:
                self._start_heartbeat()
                return

            while True:
                if not self._connected or not self._authenticated:
                    return
                if self.gateway_info is None or self.gateway_info.table_id != table_id:
                    return
                if table_id in self._metadata_loaded_tables:
                    break
                if time.monotonic() > deadline:
                    _LOGGER.warning(
                        "Bootstrap for table %d timed out after %.0fs — starting heartbeat",
                        table_id,
                        _STARTUP_BOOTSTRAP_TIMEOUT_SECONDS,
                    )
                    break

                attempt += 1

                if table_id not in self._get_devices_loaded_tables:
                    result = await self._send_query_and_wait("get_devices", table_id)
                    if result != "completed":
                        _LOGGER.debug(
                            "Startup GetDevices for table %d attempt %d ended with %s"
                            " (backoff=%.1fs)",
                            table_id, attempt, result, backoff,
                        )
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, _STARTUP_BOOTSTRAP_MAX_BACKOFF_SECONDS)
                        continue

                if table_id in self._metadata_loaded_tables:
                    break

                result = await self._send_query_and_wait("metadata", table_id)
                if result == "completed":
                    break

                _LOGGER.debug(
                    "Startup metadata for table %d attempt %d ended with %s"
                    " (backoff=%.1fs)",
                    table_id, attempt, result, backoff,
                )
                self._metadata_requested_tables.discard(table_id)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _STARTUP_BOOTSTRAP_MAX_BACKOFF_SECONDS)

            if self._connected and self._authenticated:
                self._start_heartbeat()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # A failed write here used to end the task before the heartbeat
            # started, leaving a "connected" link nothing would ever check.
            _LOGGER.warning(
                "Startup queries for table %d failed (%s) — dropping the link to retry",
                table_id,
                exc,
            )
            self.hass.async_create_task(self._drop_stalled_link(self._client))
        finally:
            if self._startup_bootstrap_table_id == table_id:
                self._startup_bootstrap_task = None
                self._startup_bootstrap_table_id = None
            self._resolve_bootstrap_waiter("get_devices", table_id, "canceled")
            self._resolve_bootstrap_waiter("metadata", table_id, "canceled")

    # ------------------------------------------------------------------
    # HVAC capability tracking, pending guard, and setpoint retry
    # ------------------------------------------------------------------

    def _update_observed_hvac_capability(self, zone_key: str, zone: HvacZone) -> None:
        """Accumulate observed HVAC capability from status events.

        Accumulates observed capability — each status event can
        reveal new capabilities even if GetDevicesMetadata returns 0x00.
        """
        prev = self.observed_hvac_capability.get(zone_key, 0)
        cap = prev

        active_status = zone.zone_status & 0x0F
        if active_status == 2:
            cap |= HVAC_CAP_AC
        elif active_status == 3:
            cap |= HVAC_CAP_HEAT_PUMP | HVAC_CAP_AC
        elif active_status == 4:
            cap |= HVAC_CAP_ELECTRIC_HEAT  # Electric heat (distinct from gas)
        elif active_status in (5, 6):
            cap |= HVAC_CAP_GAS

        if zone.heat_mode in (1, 3):
            if zone.heat_source == 0:
                cap |= HVAC_CAP_GAS
            elif zone.heat_source == 1:
                cap |= HVAC_CAP_HEAT_PUMP
        if zone.heat_mode in (2, 3):
            cap |= HVAC_CAP_AC
        if zone.fan_mode == 2:
            cap |= HVAC_CAP_MULTISPEED_FAN

        if cap != prev:
            self.observed_hvac_capability[zone_key] = cap
            _LOGGER.debug(
                "HVAC %s: observed capability 0x%02X→0x%02X (status=%d mode=%d src=%d fan=%d)",
                zone_key, prev, cap,
                active_status, zone.heat_mode, zone.heat_source, zone.fan_mode,
            )

    def _handle_hvac_zone(self, zone: HvacZone) -> None:
        """Apply the pending command guard and update hvac_zones / _hvac_zone_states.

        Always updates observed capability and triggers metadata request.
        Only updates state dicts if the event is not suppressed by the guard.
        Suppresses stale status echoes during the pending-command window.
        """
        key = _device_key(zone.table_id, zone.device_id)
        self._ensure_metadata_for_table(zone.table_id)
        self._update_observed_hvac_capability(key, zone)

        pending = self._pending_hvac.get(key)
        if pending is not None:
            age = time.monotonic() - pending.sent_at
            window = (
                HVAC_PRESET_PENDING_WINDOW_S if pending.is_preset_change
                else HVAC_SETPOINT_PENDING_WINDOW_S if pending.is_setpoint_change
                else HVAC_PENDING_WINDOW_S
            )
            if age <= window:
                low_ok = abs(zone.low_trip_f - pending.low_trip_f) <= 1
                high_ok = abs(zone.high_trip_f - pending.high_trip_f) <= 1
                matches = (
                    zone.heat_mode == pending.heat_mode
                    and zone.heat_source == pending.heat_source
                    and zone.fan_mode == pending.fan_mode
                    and low_ok and high_ok
                )
                if not matches:
                    _LOGGER.debug(
                        "HVAC guard: suppressing stale echo for %s (age=%.1fs window=%.0fs)",
                        key, age, window,
                    )
                    return  # suppress — do not update hvac_zones
                # Matched — gateway confirmed our command
                if not pending.is_preset_change:
                    # Clear pending immediately (preset guard holds full window)
                    self._pending_hvac.pop(key, None)
                    if key in self._hvac_retry_handles:
                        self._hvac_retry_handles.pop(key).cancel()
                    _LOGGER.debug("HVAC guard: command confirmed for %s (age=%.1fs)", key, age)
            else:
                # Window expired — clear stale pending
                self._pending_hvac.pop(key, None)

        if is_valid_device_id(zone.device_id):
            self.hvac_zones[key] = zone
            self._hvac_zone_states[key] = zone
        else:
            _LOGGER.debug("Skipping HvacZone with invalid device_id=0x%02x", zone.device_id)

    def _schedule_setpoint_retry(self, zone_key: str) -> None:
        """Schedule a setpoint verification/retry check after HVAC_SETPOINT_RETRY_DELAY_S.

        WRITE_TYPE_NO_RESPONSE writes
        can be silently dropped by the BLE stack; this ensures eventual delivery.
        """
        if zone_key in self._hvac_retry_handles:
            self._hvac_retry_handles.pop(zone_key).cancel()

        def _callback() -> None:
            self.hass.async_create_task(self._do_retry_setpoint(zone_key))

        self._hvac_retry_handles[zone_key] = self.hass.loop.call_later(
            HVAC_SETPOINT_RETRY_DELAY_S, _callback
        )

    async def _do_retry_setpoint(self, zone_key: str) -> None:
        """Re-send an unconfirmed HVAC setpoint command.

        Uses exact values from PendingHvacCommand — no re-merging.
        Retries the setpoint write with the exact prior values.
        """
        pending = self._pending_hvac.get(zone_key)
        if pending is None or not pending.is_setpoint_change:
            return  # already confirmed — nothing to do
        if pending.retry_count >= HVAC_SETPOINT_MAX_RETRIES:
            _LOGGER.warning(
                "HVAC setpoint retries exhausted (%d) for %s — giving up",
                HVAC_SETPOINT_MAX_RETRIES, zone_key,
            )
            self._pending_hvac.pop(zone_key, None)
            return
        _LOGGER.debug(
            "HVAC setpoint retry %d/%d for %s (low=%d high=%d)",
            pending.retry_count + 1, HVAC_SETPOINT_MAX_RETRIES, zone_key,
            pending.low_trip_f, pending.high_trip_f,
        )
        cmd = self._cmd.build_action_hvac(
            pending.table_id, pending.device_id,
            pending.heat_mode, pending.heat_source, pending.fan_mode,
            pending.low_trip_f, pending.high_trip_f,
        )
        await self.async_send_command(cmd)
        self._pending_hvac[zone_key] = replace(
            pending,
            retry_count=pending.retry_count + 1,
            sent_at=time.monotonic(),
        )
        self._schedule_setpoint_retry(zone_key)

    async def async_set_generator(
        self, table_id: int, device_id: int, run: bool
    ) -> None:
        """Send a generator start/stop command."""
        cmd = self._cmd.build_action_generator(table_id, device_id, run)
        await self.async_send_command(cmd)

    async def async_set_rgb(
        self,
        table_id: int,
        device_id: int,
        mode: int = 0x01,
        red: int = 255,
        green: int = 255,
        blue: int = 255,
        auto_off: int = 0xFF,
        blink_on_interval: int = 0,
        blink_off_interval: int = 0,
        transition_interval: int = 1000,
    ) -> None:
        """Send an RGB light command."""
        cmd = self._cmd.build_action_rgb(
            table_id, device_id, mode, red, green, blue,
            auto_off, blink_on_interval, blink_off_interval, transition_interval,
        )
        await self.async_send_command(cmd)

    async def async_clear_lockout(self) -> None:
        """Send lockout clear sequence (0x55 arm → 100ms → 0xAA clear).

        Preferred path: raw writes to CAN_WRITE characteristic.
        Fallback: COBS-encoded via DATA_WRITE.
        Throttled to one attempt per 5 seconds.

        Reference: INTERNALS.md § In-Motion Lockout
        """
        if self._can_ble_confirmed:
            _LOGGER.warning(
                "Lockout clear ignored for IDS-CAN BLE gateway — MyRVLink 0x55/0xAA sequence is not a CAN frame"
            )
            return

        now = time.monotonic()
        if now - self._last_lockout_clear < LOCKOUT_CLEAR_THROTTLE:
            _LOGGER.warning("Lockout clear throttled (min %ss)", LOCKOUT_CLEAR_THROTTLE)
            return
        self._last_lockout_clear = now

        if not self._client or not self._connected:
            raise BleakError("Not connected to gateway")

        arm = bytes([0x55])
        clear = bytes([0xAA])

        if self._has_can_write:
            _LOGGER.info("Lockout clear: writing 0x55 → CAN_WRITE")
            await self._client.write_gatt_char(CAN_WRITE_CHAR_UUID, arm, response=False)
            await asyncio.sleep(0.1)
            _LOGGER.info("Lockout clear: writing 0xAA → CAN_WRITE")
            await self._client.write_gatt_char(CAN_WRITE_CHAR_UUID, clear, response=False)
        else:
            _LOGGER.info("Lockout clear: CAN_WRITE not available, using DATA_WRITE fallback")
            await self._client.write_gatt_char(
                DATA_WRITE_CHAR_UUID, cobs_encode(arm), response=False
            )
            await asyncio.sleep(0.1)
            await self._client.write_gatt_char(
                DATA_WRITE_CHAR_UUID, cobs_encode(clear), response=False
            )

    async def async_refresh_metadata(self) -> None:
        """Re-request device metadata for all known table IDs."""
        if self._can_ble_confirmed:
            _LOGGER.info(
                "Refresh Metadata ignored for IDS-CAN BLE gateway — names are learned from DEVICE_ID broadcasts"
            )
            return

        # Reset per-table state so all tables can be re-requested
        self._metadata_requested_tables.clear()
        self._metadata_loaded_tables.clear()
        self._metadata_rejected_tables.clear()
        self._metadata_retry_counts.clear()
        self._metadata_retry_pending.clear()
        self._pending_metadata_cmdids.clear()
        self._pending_metadata_entries.clear()
        self._pending_get_devices_cmdids.clear()

        # Collect all known table IDs: gateway, previously loaded metadata,
        # and all observed device status tables (covers tables we saw via status
        # events but may not have successfully loaded metadata for)
        table_ids: set[int] = set()
        if self.gateway_info:
            table_ids.add(self.gateway_info.table_id)
        for meta in self._metadata_raw.values():
            table_ids.add(meta.table_id)
        for status_dict in (
            self.relays, self.dimmable_lights, self.rgb_lights, self.covers,
            self.hvac_zones, self.tanks, self.device_online, self.device_locks,
            self.generators, self.hour_meters, self.levelers, self.tank_alerts, self.unknown_devices,
        ):
            for key in status_dict:
                t = int(key.split(":")[0], 16)
                if t != 0:
                    table_ids.add(t)
        for tid in sorted(table_ids):
            await self._send_metadata_request(tid)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def async_connect(self) -> None:
        """Establish BLE connection and authenticate."""
        if self._closed:
            return
        async with self._connect_lock:
            if self._closed or self._connected:
                return
            await self._do_connect()
            if self._closed and self._client:
                # Unloaded while this connect was in flight — don't keep the
                # link the ladder just established.
                client, self._client = self._client, None
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass

    async def async_disconnect(self) -> None:
        """Disconnect from the gateway and permanently close this coordinator.

        This is a terminal teardown — it is only called when the config entry is
        unloaded or when a stale coordinator is superseded during setup.  Set
        ``_closed`` first so that the ``client.disconnect()`` below (which fires
        ``_on_disconnect``) and any in-flight connect ladder cannot re-arm a
        reconnect on this dead instance.
        """
        self._closed = True
        self._stop_heartbeat()
        self._cancel_startup_bootstrap()
        self._cancel_reconnect()
        self._stop_pairing_adv_watch()
        if self._awaiting_connect_press:
            self._delete_connect_press_issue()
        self._stop_rc_session_janitor()
        # Hand back any session we still own BEFORE the link goes: the device
        # keeps a session after a disconnect, so unloading or reloading the
        # entry would otherwise leave the panel locked out until a power cycle.
        if self._rc_session_dirty and self._client and self._connected:
            await self._async_release_all_rc_sessions("coordinator shutting down")
        self._connected = False
        self._authenticated = False
        if self._client:
            try:
                await self._client.disconnect()
            except BleakError:
                pass
            self._client = None
        self._decoder.reset()

    async def _do_connect(self) -> None:
        """Internal connect routine with retry logic."""
        # Waiting for Connect: one attempt per round.  More would only collect
        # "repeated attempts" refusals from the gateway.
        max_attempts = 1 if self._awaiting_connect_press else 3
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            if self._closed:
                return
            try:
                await self._try_connect(attempt)
                self._pin_refused = False
                if self._authenticated:
                    self._proxy_skip_suspended = False
                    self._clear_auth_refusals()
                return
            except Exception as exc:
                last_exc = exc
                _LOGGER.warning(
                    "Connection attempt %d/%d failed: %s",
                    attempt, max_attempts, exc,
                )
                self._note_auth_refusal(exc)
                if self._pair_skipped_this_attempt and not self._proxy_skip_suspended:
                    self._proxy_skip_suspended = True
                    _LOGGER.info(
                        "Attempt without pair() through proxy %s failed — "
                        "pairing on the next attempts",
                        self._current_connect_source,
                    )
                if self._client:
                    try:
                        await asyncio.wait_for(
                            self._client.disconnect(), _STALLED_DISCONNECT_TIMEOUT_S
                        )
                    except Exception:
                        pass
                    self._client = None
                self._connected = False
                self._authenticated = False

                if self._awaiting_connect_press:
                    break
                if attempt < max_attempts:
                    delay = 3 * attempt
                    _LOGGER.info("Retrying in %ds...", delay)
                    await asyncio.sleep(delay)

        assert last_exc is not None

        if self._closed:
            return

        # Every attempt was refused because the adapter holding the bond could
        # not take the connection (not hearing the gateway, or no free slot).
        # That says nothing about the bond, and the fallbacks below would only
        # try paths that cannot authenticate (or pair on another adapter), so
        # just let the reconnect backoff try again.
        self._pin_refused = _is_pin_refusal(last_exc)
        if self._pin_refused:
            _LOGGER.warning(
                "Could not connect to %s through the adapter holding its bond; "
                "will retry: %s",
                self.address, last_exc,
            )
            raise last_exc

        # The gateway refuses pairing until Connect is pressed; no other path
        # (stale-bond removal, direct adapters) can get past that.
        if self._awaiting_connect_press:
            raise last_exc

        # Stale bond detection: if BlueZ reported "already bonded" at any point
        # this session but all connection attempts still failed, the bond is stale
        # (e.g. created by a prior push_button session or after a gateway reset).
        # _pin_already_bonded is a sticky flag — unlike _pin_dbus_succeeded it is
        # NOT cleared by _on_disconnect, so it survives across the retry loop.
        # We remove the stale bond and attempt one fresh PIN pairing.
        #
        # A bond that has authenticated before is left alone: failed connects
        # are then far more likely a weak link than bad keys, and deleting it
        # forces a full passkey pairing on every later attempt.
        if (
            (self.is_pin_gateway or self.is_x180t_gateway)
            and self._pin_already_bonded
            and await self._async_has_proven_bond()
        ):
            _LOGGER.warning(
                "%s gateway %s: all connection attempts failed; keeping the BlueZ "
                "bond because it has authenticated before.  If the gateway was "
                "reset or replaced, delete and re-add it to pair again",
                "X180T" if self.is_x180t_gateway else "PIN",
                self.address,
            )
        elif (self.is_pin_gateway or self.is_x180t_gateway) and self._pin_already_bonded:
            _LOGGER.warning(
                "%s gateway %s: BlueZ bond present but all connection attempts failed "
                "— removing stale bond and retrying with fresh pairing",
                "X180T" if self.is_x180t_gateway else "PIN",
                self.address,
            )
            removed = await remove_bond(self.address, self._connect_adapter)
            if removed:
                _LOGGER.info(
                    "Stale bond removed for %s — attempting fresh PIN pairing",
                    self.address,
                )
                self._pin_dbus_succeeded = False
                self._pin_already_bonded = False
                try:
                    await self._try_connect(max_attempts + 1)
                    return
                except Exception as stale_exc:
                    last_exc = stale_exc
                    _LOGGER.warning(
                        "Re-pair attempt after stale bond removal failed for %s: %s",
                        self.address, stale_exc,
                    )

        # A bonded gateway is already pinned to the adapter holding its bond.
        # The fallback below walks every local adapter — including ones without
        # the bond, where it would attempt a pairing — and does not actually
        # pin the path, so it can only make things worse here.
        if self._pinned_sources:
            raise last_exc

        # All HA-routed attempts failed — try direct HCI adapters as fallback.
        # This handles the case where the ESPHome BT proxy has no free slots
        # but a local USB/onboard adapter can reach the gateway.
        _LOGGER.warning(
            "All %d HA-routed connection attempts failed for %s; "
            "trying direct HCI adapter fallback",
            max_attempts, self.address,
        )
        try:
            hci_adapters = sorted(
                name
                for name in await asyncio.to_thread(os.listdir, "/sys/class/bluetooth")
                if name.startswith("hci")
            )
        except OSError:
            hci_adapters = ["hci0"]
        if not hci_adapters:
            hci_adapters = ["hci0"]
        for adapter in hci_adapters:
            if self._closed:
                return
            _LOGGER.info(
                "Direct BLE connect to %s via %s", self.address, adapter,
            )
            try:
                await self._try_connect_direct(adapter)
                _LOGGER.info(
                    "Direct connect succeeded via %s for %s",
                    adapter, self.address,
                )
                return
            except Exception as exc:
                _LOGGER.debug("Direct connect via %s failed: %s", adapter, exc)
                if self._client:
                    try:
                        await self._client.disconnect()
                    except Exception:
                        pass
                    self._client = None
                self._connected = False
                self._authenticated = False

        # All paths exhausted
        raise last_exc

    # ------------------------------------------------------------------
    # Push-to-pair over a proxy: bond reuse and lost pairing (issue #24)
    # ------------------------------------------------------------------

    def _chosen_source_is_proxy(self) -> bool:
        """True when the source picked for this attempt is not a local adapter.

        Known before connecting, unlike ``_link_via_proxy``; Home Assistant may
        still route the link elsewhere, so use it only for logging.
        """
        source = self._current_connect_source
        return bool(source) and (
            _normalize_source(source) not in self._local_adapter_macs
        )

    def _proxy_holds_bond(self) -> bool:
        """True when the link goes through a proxy that authenticated before.

        The stored bonded source is written only after a successful
        authentication, so a proxy there holds a working bond.
        """
        if (
            not self._link_via_proxy
            or not self.connection_source
            or self._proxy_skip_suspended
        ):
            return False
        stored = self.entry.options.get(CONF_BONDED_SOURCE)
        return bool(stored) and _normalize_source(stored) == _normalize_source(
            self.connection_source
        )

    async def _pair(self, client: BleakClient) -> bool:
        """client.pair(), cut short through a proxy when the gateway hangs.

        A hang (Connect pressed, pairing accepted but never finished) is
        recorded so that, while waiting for Connect, the next attempt comes
        within seconds instead of after the usual retry interval, and raised
        so the attempt ends now rather than reading from a half-paired link.
        """
        if not self._link_via_proxy:
            return await client.pair()
        try:
            async with asyncio.timeout(_PROXY_PAIR_TIMEOUT_S):
                return await client.pair()
        except TimeoutError as exc:
            self._note_pairing_hang()
            raise _PairingHang(
                f"pair() through proxy {self.connection_source} did not finish "
                f"within {_PROXY_PAIR_TIMEOUT_S:.0f}s: the gateway accepted "
                "pairing but did not complete it"
            ) from exc
        except BleakError as exc:
            # bleak-esphome's own 30 s limit, should ours not apply.
            if "timeout" in str(exc).lower():
                self._note_pairing_hang()
                raise _PairingHang(str(exc)) from exc
            raise

    def _note_pairing_hang(self) -> None:
        self._pairing_hang_at = time.monotonic()
        if self._awaiting_connect_press:
            _LOGGER.info(
                "%s accepted pairing but did not finish it (Connect is pressed) "
                "— retrying in %.0fs",
                self.address, _PAIRING_HANG_RETRY_S,
            )

    def _recent_pairing_hang(self) -> bool:
        return (
            self._pairing_hang_at > 0
            and time.monotonic() - self._pairing_hang_at < _PAIRING_HANG_WINDOW_S
        )

    def _note_auth_refusal(self, exc: BaseException) -> None:
        """Count an attempt the gateway refused with insufficient authentication.

        Only push-to-pair MyRvLink gateways, and only attempts that reached
        Step 1: PIN gateways have their own bond recovery, and CAN-BLE gateways
        authenticate at the CAN layer, where error 5 has other causes (such as
        a proxy taking over from a missing local adapter).  Other failures
        (timeouts, no free slot) say nothing about the pairing and neither
        count nor reset the tally.
        """
        if (
            self.is_pin_gateway
            or self.is_x180t_gateway
            or self._can_ble_confirmed
            or not self._attempt_reached_step1
            or not _is_insufficient_auth(exc)
        ):
            return
        self._auth_refusals += 1
        if (
            self._auth_refusals >= _AUTH_REFUSALS_BEFORE_REPAIR
            and not self._awaiting_connect_press
        ):
            self._enter_awaiting_connect_press()

    @property
    def _connect_press_issue_id(self) -> str:
        return f"{ISSUE_CONNECT_PRESS_NEEDED}_{self.entry.entry_id}"

    def _enter_awaiting_connect_press(self) -> None:
        """Stop retrying fast and ask the user to press Connect."""
        self._awaiting_connect_press = True
        _LOGGER.warning(
            "%s refused %d connection attempts in a row because the link is not "
            "encrypted: its pairing is gone and it accepts a new one only "
            "while Connect is pressed on the OneControl panel.  Retrying every "
            "%.0fs (at once if the gateway advertises that pairing is open)",
            self.address, self._auth_refusals, _AWAITING_CONNECT_RETRY_S,
        )
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._connect_press_issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_CONNECT_PRESS_NEEDED,
                translation_placeholders={
                    "name": self.entry.title,
                    "retry": f"{_AWAITING_CONNECT_RETRY_S:.0f}",
                },
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not raise the Connect repair issue: %s", exc)
        self._start_pairing_adv_watch()

    def _clear_auth_refusals(self) -> None:
        """Reset after a successful authentication; clear the repair issue."""
        self._auth_refusals = 0
        if not self._awaiting_connect_press:
            return
        self._awaiting_connect_press = False
        _LOGGER.info("%s accepted the connection again — pairing restored", self.address)
        self._delete_connect_press_issue()
        self._stop_pairing_adv_watch()

    def _delete_connect_press_issue(self) -> None:
        try:
            ir.async_delete_issue(self.hass, DOMAIN, self._connect_press_issue_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not delete the Connect repair issue: %s", exc)

    def _start_pairing_adv_watch(self) -> None:
        """Watch advertisements for the pairing window opening (Connect pressed)."""
        if self._pairing_adv_unsub is not None:
            return
        try:
            self._pairing_adv_unsub = bluetooth.async_register_callback(
                self.hass,
                self._on_pairing_advertisement,
                # connectable=False: hear the advertisement from any scanner.
                bluetooth.BluetoothCallbackMatcher(
                    address=self.address, connectable=False
                ),
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not watch advertisements for %s: %s", self.address, exc)

    def _stop_pairing_adv_watch(self) -> None:
        unsub, self._pairing_adv_unsub = self._pairing_adv_unsub, None
        if unsub is not None:
            unsub()

    @callback
    def _on_pairing_advertisement(self, service_info: Any, change: Any) -> None:
        """Connect at once when the gateway advertises that pairing is open."""
        if self._closed or self._connected or not self._awaiting_connect_press:
            return
        try:
            capabilities = parse_gateway_advertisement(
                service_info.manufacturer_data, service_info.service_uuids
            )
        except Exception:  # noqa: BLE001
            return
        if not capabilities.pairing_enabled:
            return
        now = time.monotonic()
        if (
            now - self._pairing_adv_last_trigger < _PAIRING_ADV_TRIGGER_MIN_INTERVAL_S
            or self._connect_lock.locked()
        ):
            return
        self._pairing_adv_last_trigger = now
        _LOGGER.info(
            "%s advertises that pairing is open (Connect pressed) — connecting now",
            self.address,
        )
        self._cancel_reconnect()
        self.hass.async_create_background_task(
            self._connect_after_connect_press(),
            f"ha_onecontrol connect after Connect pressed {self.address}",
        )

    async def _connect_after_connect_press(self) -> None:
        try:
            await self.async_connect()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Connect after the pairing window opened failed: %s", exc)
            self._schedule_reconnect()
            return
        if self._authenticated:
            self._consecutive_failures = 0

    @property
    def is_pin_gateway(self) -> bool:
        """True if this gateway uses PIN-based BLE pairing."""
        return self._pairing_method == "pin"

    @property
    def pinning_active(self) -> bool:
        """True when connections are restricted to the adapter holding the bond."""
        return bool(self._pinned_sources) and pinned_client_class() is not None

    @property
    def is_x180t_gateway(self) -> bool:
        """True for Unity X180T CAN-BLE gateways."""
        return self._gateway_family == GATEWAY_FAMILY_X180T

    async def _try_connect(self, attempt: int) -> None:
        """Single connection attempt — connect, pair, authenticate."""
        _LOGGER.info(
            "Connecting to OneControl gateway %s (attempt %d, method=%s)",
            self.address, attempt, self._pairing_method,
        )

        # ── Source-pinning: prefer the adapter where the bond lives ─────────
        # CONF_BONDED_SOURCE records the HA scanner source (hciX adapter MAC
        # or ESPHome proxy name) that carries the BLE bond (LTK).  For bonds
        # created via local BlueZ D-Bus pairing the LTK lives on the local
        # adapter — connecting through a proxy would produce an unencrypted
        # link, causing INSUF_AUTH (status=5) on secured characteristics and
        # a gateway-initiated disconnect (error 19).  We therefore check BlueZ
        # at connect time and, when a local bond exists, always prefer a local
        # HCI scanner candidate over any proxy — regardless of what
        # CONF_BONDED_SOURCE currently stores.
        device = None
        self._current_connect_source = None
        self._connect_adapter = None
        self._link_via_proxy = False
        self._proxy_pair_skipped = False
        self._pair_skipped_this_attempt = False
        self._attempt_reached_step1 = False
        bonded_source: str | None = self.entry.options.get(CONF_BONDED_SOURCE)

        candidates_known = True
        try:
            candidates = bluetooth.async_scanner_devices_by_address(
                self.hass, self.address, connectable=True
            )
        except Exception:  # API unavailable on this HA version
            candidates = []
            candidates_known = False

        # Check whether BlueZ holds a local bond for this device.  If so,
        # prefer a local HCI adapter scanner over any proxy — the LTK is only
        # usable via the local radio, and only via the adapter that holds it.
        bonded_paths = await async_get_bonded_device_paths(self.address)
        bonded_macs = set(bonded_paths)
        locally_bonded = bool(bonded_macs)
        local_macs = await async_get_local_adapter_macs()
        self._local_adapter_macs = frozenset(_normalize_source(m) for m in local_macs)
        candidate_sources = [c.scanner.source for c in candidates]
        _LOGGER.debug(
            "Bond check %s: locally_bonded=%s bonded_macs=%s local_macs=%s "
            "candidate_sources=%s",
            self.address, locally_bonded, bonded_macs, local_macs, candidate_sources,
        )

        # ── Pin a bonded gateway to the adapter holding its bond ─────────────
        # Home Assistant routes every connection itself and ignores which
        # adapter's BLEDevice we pass in, so preferring an adapter below does
        # not decide the path.  A bonded link only authenticates through the
        # adapter that holds the bond: any other adapter or proxy fails with
        # insufficient authentication (or, on a second local adapter, can hang
        # a GATT read).  The pinned client restricts Home Assistant's choice to
        # the bonded adapter(s); see the ha-ble-pinning library.
        self._pinned_sources = frozenset(_normalize_source(m) for m in bonded_macs)
        self._pinned_device_paths = frozenset(bonded_paths.values())
        bonded_adapters = {
            mac: path.split("/")[3] if path.count("/") >= 4 else ""
            for mac, path in sorted(bonded_paths.items())
        }
        if bonded_adapters != self.bonded_adapters:
            self.bonded_adapters = bonded_adapters
            # Let the diagnostic sensor appear/update even if this connect is
            # refused below — that is exactly when it is most useful.
            self.async_update_listeners()
        # A proxy can hold its own bond (pre-bonded ESP32, see README).  The
        # stored source is only written after a successful authentication, so
        # a proxy there has proven it works; it is allowed as a second choice,
        # used only when no bonded local adapter can take the connection.
        local_norm = {_normalize_source(m) for m in local_macs}
        self._fallback_sources = (
            frozenset({_normalize_source(bonded_source)})
            if self._pinned_sources
            and bonded_source
            and _normalize_source(bonded_source) not in local_norm
            else frozenset()
        )
        self.fallback_source = bonded_source if self._fallback_sources else None
        allowed = self._pinned_sources | self._fallback_sources
        pinned_cls = pinned_client_class() if self._pinned_sources else None
        if self._pinned_sources:
            pinned_text = ", ".join(sorted(bonded_macs))
            if self._fallback_sources:
                pinned_text += f"; then {bonded_source}, which authenticated before"
            if candidates_known and not any(
                _normalize_source(c.scanner.source) in allowed for c in candidates
            ):
                raise PinnedAdapterUnavailable(
                    f"{self.address}: no path able to authenticate ({pinned_text}) "
                    "has heard the gateway recently; not connecting through "
                    "another adapter or proxy, which cannot authenticate"
                )
            _LOGGER.info(
                "Connecting to %s only through the adapter holding its bond (%s)%s",
                self.address,
                pinned_text,
                "" if pinned_cls else " — pinning unavailable on this Home "
                "Assistant version, will check the path after connecting",
            )

        # ── PIN gateways must always use a local HCI adapter ────────────────
        # BlueZ D-Bus pairing (required for PIN/passkey exchange) does not work
        # through ESPHome BT proxies — the proxy radio is remote and BlueZ
        # cannot perform SMP key exchange over it.  Force local HCI regardless
        # of adapter scores, bond state, or CONF_BONDED_SOURCE.
        if self.is_pin_gateway and candidates:
            _pin_local = _pick_local_candidate(
                candidates, local_macs, bonded_macs, bonded_source
            )
            if _pin_local is not None:
                device = _pin_local.ble_device
                self._current_connect_source = _pin_local.scanner.source
                _LOGGER.info(
                    "PIN gateway %s: %s local HCI adapter %s "
                    "(proxy pairing unsupported)",
                    self.address,
                    "pinned to" if self._pinned_sources else "preferring",
                    self._current_connect_source,
                )
            else:
                _LOGGER.warning(
                    "PIN gateway %s: no local HCI scanner visible — "
                    "will attempt via proxy but pairing will likely fail",
                    self.address,
                )

        if device is None and locally_bonded and candidates:
            local_candidate = _pick_local_candidate(
                candidates, local_macs, bonded_macs, bonded_source
            )
            if local_candidate is not None:
                device = local_candidate.ble_device
                self._current_connect_source = local_candidate.scanner.source
                _LOGGER.info(
                    "Connecting to %s via local HCI adapter %s (local BlueZ bond)",
                    self.address, self._current_connect_source,
                )
            else:
                _LOGGER.debug(
                    "Local BlueZ bond for %s but no local HCI scanner candidate "
                    "(local_macs=%s, candidate_sources=%s) — falling back",
                    self.address, local_macs, candidate_sources,
                )

        if device is None and bonded_source and candidates:
            preferred = next(
                (c for c in candidates if c.scanner.source == bonded_source), None
            )
            if preferred is not None:
                device = preferred.ble_device
                self._current_connect_source = preferred.scanner.source
                _LOGGER.info(
                    "Connecting to %s via bonded source %s (attempt %d)",
                    self.address, bonded_source, attempt,
                )
            else:
                _LOGGER.warning(
                    "Bonded source %s not available for %s — falling back to HA routing",
                    bonded_source, self.address,
                )

        if device is None:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if device is not None and candidates:
                # Capture the source so we can persist it on auth success.
                # Prefer a local HCI adapter (MAC-address source) over a proxy
                # so that the D-Bus agent works and the LTK is stored locally.
                addr_upper = self.address.upper()
                addr_candidates = [
                    c for c in candidates
                    if c.ble_device.address.upper() == addr_upper
                ]
                local_preferred = next(
                    (c for c in addr_candidates
                     if c.scanner.source.upper().replace(":", "") in
                        {m.replace(":", "") for m in local_macs}),
                    None,
                )
                matched = local_preferred or (addr_candidates[0] if addr_candidates else None)
                self._current_connect_source = matched.scanner.source if matched else None
                # HA records the scanner that owns the device it handed back;
                # trust that over the guess above when it is available.
                details = getattr(device, "details", None)
                if isinstance(details, dict) and isinstance(details.get("source"), str):
                    self._current_connect_source = details["source"]

        if device is None:
            raise BleakError(
                f"OneControl device {self.address} not found by HA Bluetooth"
            )

        # Scope every BlueZ bond check / pairing call below to the adapter this
        # connection uses.  With two local adapters BlueZ has a device object
        # under each, and the other adapter's pairing state is irrelevant here.
        if self._current_connect_source and _normalize_source(
            self._current_connect_source
        ) in {_normalize_source(m) for m in local_macs}:
            self._connect_adapter = self._current_connect_source

        # ── D-Bus setup BEFORE Bleak connect ──────────────────────────
        self._push_button_dbus_ok = False

        if self.is_pin_gateway:
            # Register the PIN agent NOW so it is waiting when BlueZ asks
            # for the PIN during client.pair() after GATT connect.
            # We do NOT call Device1.Pair() here — that is done post-connect,
            # matching the Android flow: connectGatt() → createBond() in
            # onConnectionStateChange.
            ctx = await prepare_pin_agent(
                self.address, self._bluetooth_pin, self._connect_adapter
            )
            self._pin_agent_ctx = ctx
            if ctx and ctx.already_bonded:
                self._pin_dbus_succeeded = True
                self._pin_already_bonded = True
                _LOGGER.info(
                    "PIN gateway %s — already bonded, connecting directly",
                    self.address,
                )
        elif self.is_x180t_gateway:
            # Official X180T flow connects first, then creates the bond.
            # Use PIN pairing if configured, otherwise use Just Works
            if self._pairing_method == "pin":
                _LOGGER.info(
                    "X180T gateway %s (pairing_method=PIN) — registering PIN agent",
                    self.address,
                )
                ctx = await prepare_pin_agent(
                    self.address, self._bluetooth_pin, self._connect_adapter
                )
                self._pin_agent_ctx = ctx
                if ctx and ctx.already_bonded:
                    self._pin_dbus_succeeded = True
                    self._pin_already_bonded = True
                    _LOGGER.info(
                        "X180T gateway %s — already bonded with PIN, connecting directly",
                        self.address,
                    )
            else:
                _LOGGER.info(
                    "X180T gateway %s (pairing_method=%s) — registering Just Works agent",
                    self.address,
                    self._pairing_method,
                )
                ctx = await prepare_push_button_agent(
                    self.address, self._connect_adapter
                )
                self._pin_agent_ctx = ctx
                if ctx and ctx.already_bonded:
                    self._push_button_dbus_ok = True
                    self._pin_already_bonded = True
                    _LOGGER.info(
                        "X180T gateway %s — already bonded, connecting directly",
                        self.address,
                    )
                else:
                    _LOGGER.debug(
                        "X180T gateway %s — agent registered: %s",
                        self.address,
                        ctx.agent_registered if ctx else "ctx is None",
                    )
        elif is_pin_pairing_supported():
            _LOGGER.info(
                "PushButton gateway — attempting D-Bus Just Works pairing "
                "with %s before connect",
                self.address,
            )
            dbus_ok = await pair_push_button(
                self.address, timeout=30.0, adapter=self._connect_adapter
            )
            if dbus_ok:
                self._push_button_dbus_ok = True
                _LOGGER.info(
                    "D-Bus PushButton pairing OK for %s (bonded or already bonded)",
                    self.address,
                )
            elif self._chosen_source_is_proxy():
                # Connecting through a proxy: BlueZ cannot pair over it, and
                # the proxy pairs after connecting.  Not worth a warning on
                # every attempt (issue #24).
                _LOGGER.debug(
                    "D-Bus PushButton pairing not possible for %s through %s — "
                    "pairing after connect",
                    self.address, self._current_connect_source,
                )
            else:
                _LOGGER.warning(
                    "D-Bus PushButton pairing failed for %s — "
                    "will attempt Bleak pair() after connect",
                    self.address,
                )
        else:
            _LOGGER.debug("D-Bus not available — skipping pre-pairing")

        try:
            pin_kwargs: dict[str, Any] = (
                {
                    "pinned_sources": self._pinned_sources,
                    "fallback_sources": self._fallback_sources,
                }
                if pinned_cls
                else {}
            )
            client = await establish_connection(
                pinned_cls or BleakClient,
                device,
                self.address,
                disconnected_callback=self._on_disconnect,
                **pin_kwargs,
            )
            await self._complete_connect(client)
        except Exception:
            # Ensure PIN agent is cleaned up if we never reach _finish_connect
            if self._pin_agent_ctx:
                await self._pin_agent_ctx.cleanup()
                self._pin_agent_ctx = None
            raise

    async def _complete_connect(self, client: BleakClient) -> None:
        """Check the path and finish connecting, within _FINISH_CONNECT_TIMEOUT_S.

        On timeout the link is dropped and TimeoutError propagates, so the
        connect ladder retries instead of waiting forever on a GATT call.
        """
        try:
            async with asyncio.timeout(_FINISH_CONNECT_TIMEOUT_S):
                await self._check_connection_path(client)
                await self._finish_connect(client)
        except TimeoutError:
            _LOGGER.warning(
                "Connecting to %s stalled: a Bluetooth operation did not return "
                "within %.0fs of the link coming up — dropping the link and retrying",
                self.address,
                _FINISH_CONNECT_TIMEOUT_S,
            )
            try:
                await asyncio.wait_for(client.disconnect(), _STALLED_DISCONNECT_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                pass
            raise

    async def _check_connection_path(self, client: BleakClient) -> None:
        """Record which path the link really took; refuse one that bypassed the pin.

        Home Assistant picks the path at connect time, so this is the first
        point where it is known.  The pinned client should never land elsewhere;
        this check catches a Home Assistant version where the pin no longer
        takes effect, before an unauthenticated link reaches authentication.
        """
        path = connection_path(client)
        if path.source:
            self._current_connect_source = path.source
            # BlueZ bond checks and pairing below must target the adapter that
            # actually carries the link (none for a proxy).
            self._connect_adapter = path.source if path.device_path else None
        self.connection_source = path.source
        # A proxy link has a scanner source but no BlueZ device object.  When
        # the path cannot be read, assume a local link (the old behaviour).
        self._link_via_proxy = bool(
            path.source
            and path.device_path is None
            and _normalize_source(path.source) not in self._local_adapter_macs
        )
        if not self._pinned_sources:
            _LOGGER.debug("Connected to %s through %s", self.address, path.describe())
            return
        match = path_matches_pin(
            path,
            self._pinned_sources | self._fallback_sources,
            self._pinned_device_paths,
        )
        if match is None:
            _LOGGER.debug(
                "Connected to %s; could not tell which adapter carries the link",
                self.address,
            )
            return
        if match:
            _LOGGER.info(
                "Connected to %s through %s, %s",
                self.address,
                path.describe(),
                "the adapter holding its bond"
                if path.device_path in self._pinned_device_paths
                or (path.source and _normalize_source(path.source) in self._pinned_sources)
                else "a path that authenticated before",
            )
            return
        _LOGGER.warning(
            "Connected to %s through %s, which does not hold the bond — "
            "disconnecting and retrying through the bonded adapter",
            self.address, path.describe(),
        )
        # A deliberate drop must not also schedule a reconnect: the connect
        # ladder that called us retries on its own.
        try:
            client.set_disconnected_callback(None)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(client.disconnect(), _STALLED_DISCONNECT_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            pass
        raise PinnedAdapterUnavailable(
            f"{self.address}: Home Assistant connected through {path.describe()}, "
            "not the adapter holding the bond"
        )

    async def _try_connect_direct(self, adapter: str) -> None:
        """Connect directly via a local HCI adapter, bypassing HA routing.

        Used as fallback when the ESPHome BT proxy has no free connection
        slots but a local USB/onboard adapter can reach the gateway.

        Performs a BLE scan first so BlueZ discovers the device and
        populates the correct address type (public vs random). Then
        connects using the BLEDevice object.
        """
        _LOGGER.info(
            "Direct connecting to OneControl %s via %s (method=%s, scanning first)",
            self.address, adapter, self._pairing_method,
        )
        self._link_via_proxy = False
        self._proxy_pair_skipped = False
        self._pair_skipped_this_attempt = False
        self._attempt_reached_step1 = False

        ble_device = None
        scanner = BleakScanner(adapter=adapter)
        try:
            await scanner.start()
            await asyncio.sleep(5.0)
            await scanner.stop()
        except (BleakError, OSError) as scan_exc:
            raise BleakError(
                f"Scan on {adapter} failed (adapter may not exist): {scan_exc}"
            ) from scan_exc

        for dev in scanner.discovered_devices:
            if dev.address.upper() == self.address.upper():
                ble_device = dev
                break

        if ble_device is None:
            raise BleakError(f"Device {self.address} not found in scan on {adapter}")

        _LOGGER.info(
            "Found %s on %s (rssi=%s), connecting...",
            self.address, adapter, getattr(ble_device, "rssi", "?"),
        )

        self._connect_adapter = adapter
        self._push_button_dbus_ok = False
        if self.is_pin_gateway:
            ctx = await prepare_pin_agent(
                self.address, self._bluetooth_pin, self._connect_adapter
            )
            self._pin_agent_ctx = ctx
            if ctx and ctx.already_bonded:
                self._pin_dbus_succeeded = True
                self._pin_already_bonded = True
                _LOGGER.info(
                    "PIN gateway %s — already bonded on %s, connecting directly",
                    self.address, adapter,
                )
        elif self.is_x180t_gateway:
            # Use PIN pairing if configured, otherwise use Just Works
            if self._pairing_method == "pin":
                _LOGGER.info(
                    "X180T gateway %s (pairing_method=PIN) — registering PIN agent for direct connect",
                    self.address,
                )
                ctx = await prepare_pin_agent(
                    self.address, self._bluetooth_pin, self._connect_adapter
                )
                self._pin_agent_ctx = ctx
                if ctx and ctx.already_bonded:
                    self._pin_dbus_succeeded = True
                    self._pin_already_bonded = True
                    _LOGGER.info(
                        "X180T gateway %s — already bonded with PIN on %s, connecting directly",
                        self.address, adapter,
                    )
            else:
                ctx = await prepare_push_button_agent(
                    self.address, self._connect_adapter
                )
                self._pin_agent_ctx = ctx
                if ctx and ctx.already_bonded:
                    self._push_button_dbus_ok = True
                    self._pin_already_bonded = True
                    _LOGGER.info(
                        "X180T gateway %s — already bonded on %s, connecting directly",
                        self.address, adapter,
                    )
        elif is_pin_pairing_supported():
            _LOGGER.info(
                "PushButton gateway — attempting D-Bus Just Works pairing "
                "with %s before direct connect",
                self.address,
            )
            dbus_ok = await pair_push_button(
                self.address, timeout=30.0, adapter=self._connect_adapter
            )
            if dbus_ok:
                self._push_button_dbus_ok = True

        client = await establish_connection(
            BleakClient,
            ble_device,
            self.address,
            disconnected_callback=self._on_disconnect,
            adapter=adapter,
        )

        await self._finish_connect(client)

    async def _finish_connect(self, client: BleakClient) -> None:
        """Complete connection: connect, pair, enumerate, authenticate."""
        self._client = client
        self._connected = True
        self.async_set_updated_data(self._build_data())
        _LOGGER.debug("Connected to %s", self.address)

        # Official parity: request MTU 185 when supported.
        # Keep this best-effort so older backends/paths continue to work.
        try:
            if hasattr(client, "request_mtu"):
                mtu = await client.request_mtu(185)
                _LOGGER.debug("Requested MTU 185, negotiated=%s", mtu)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("MTU request not supported or failed: %s", exc)

        # ── Pairing ────────────────────────────────────────────────────
        if not self.is_pin_gateway:
            # PushButton: D-Bus Just Works pairing ran pre-connect; call pair()
            # here as a belt-and-suspenders fallback in case it didn't bond.
            if self._push_button_dbus_ok:
                _LOGGER.info(
                    "PushButton %s — skipping BLE pair(); D-Bus pairing already succeeded",
                    self.address,
                )
            elif not self.is_x180t_gateway and self._proxy_holds_bond():
                # The proxy authenticated this gateway before, so it holds the
                # bond.  Asking it to pair again on every connect is what can
                # hang (30 s) and leave the bond unusable (issue #24); the link
                # encrypts with the stored key instead.  Step 1 still pairs
                # once if the gateway answers "insufficient authentication".
                self._proxy_pair_skipped = True
                self._pair_skipped_this_attempt = True
                _LOGGER.info(
                    "PushButton %s through proxy %s, which holds the bond — "
                    "skipping pair()",
                    self.address, self.connection_source,
                )
            else:
                try:
                    if self.is_x180t_gateway:
                        if self._bluetooth_pin:
                            _LOGGER.info(
                                "X180T PushButton gateway %s — requesting post-connect BLE bond with PIN agent",
                                self.address,
                            )
                        else:
                            _LOGGER.info(
                                "X180T PushButton gateway %s — requesting post-connect BLE bond",
                                self.address,
                            )
                    else:
                        _LOGGER.debug("Requesting BLE pair (PushButton) with %s", self.address)
                    if hasattr(client, "pair"):
                        paired = await self._pair(client)
                        _LOGGER.info("BLE pair() result: %s", paired)
                        if not paired and self._link_via_proxy:
                            # The bond lives on the proxy, where BlueZ cannot
                            # see it; an already-bonded proxy reports False
                            # here and the link still authenticates.
                            _LOGGER.info(
                                "BLE pair() through proxy %s returned %s — "
                                "continuing (a proxy keeps its own bond)",
                                self.connection_source, paired,
                            )
                        elif not paired:
                            # Check if BlueZ reports bonded despite pair() returning False
                            if await async_is_locally_bonded(
                                self.address, self._connect_adapter
                            ):
                                _LOGGER.info(
                                    "BLE pair() returned %s but BlueZ reports bonded — proceeding",
                                    paired,
                                )
                                paired = True
                            else:
                                # For X180T, retry pairing once after a short delay
                                if self.is_x180t_gateway:
                                    _LOGGER.info("X180T pairing failed, retrying after delay...")
                                    await asyncio.sleep(1.0)
                                    paired = await client.pair()
                                    _LOGGER.info("BLE pair() retry result: %s", paired)
                                    if not paired and await async_is_locally_bonded(
                                        self.address, self._connect_adapter
                                    ):
                                        _LOGGER.info("BLE pair() retry failed but BlueZ reports bonded — proceeding")
                                        paired = True
                                if not paired:
                                    _LOGGER.warning(
                                        "BLE pair() failed and not bonded — auth may fail"
                                    )
                        if paired:
                            # Wait for bond to stabilize before proceeding with auth
                            await asyncio.sleep(1.0)
                            _LOGGER.debug("Bond established, proceeding with authentication")
                    else:
                        _LOGGER.debug("pair() not available on client wrapper")
                except NotImplementedError:
                    _LOGGER.info("pair() not implemented — may already be bonded")
                except Exception as exc:
                    if self.is_x180t_gateway and self.is_pin_gateway:
                        _LOGGER.warning("X180T BLE pair() failed: %s", exc)
                        raise BleakError("X180T BLE bonding failed") from exc
                    if self.is_x180t_gateway:
                        _LOGGER.warning(
                            "X180T BLE pair() failed: %s — continuing without BLE bond",
                            exc,
                        )
                    elif isinstance(exc, _PairingHang):
                        # The link is stuck mid-pairing; end this attempt now
                        # (the retry comes within seconds while waiting for
                        # Connect).
                        _LOGGER.warning("pair() failed: %s", exc)
                        raise
                    else:
                        _LOGGER.warning("pair() failed: %s — continuing", exc)
                finally:
                    if self.is_x180t_gateway and self._pin_agent_ctx:
                        await self._pin_agent_ctx.cleanup()
                        self._pin_agent_ctx = None
        else:
            if self.is_x180t_gateway:
                # Official X180T flow bonds first, then performs key/seed
                # unlock.  The PIN agent is already registered so BlueZ can
                # answer DisplayOnly/passkey requests during pair().
                try:
                    if self._pin_already_bonded:
                        _LOGGER.info(
                            "X180T PIN gateway %s — already bonded, skipping pair()",
                            self.address,
                        )
                    elif hasattr(client, "pair"):
                        _LOGGER.info("X180T PIN gateway %s — requesting BLE bond", self.address)
                        paired = await client.pair()
                        self._pin_dbus_succeeded = bool(paired)
                        _LOGGER.info("X180T BLE pair() result: %s", paired)
                        if not paired:
                            raise BleakError("X180T BLE PIN bonding returned False")
                    else:
                        _LOGGER.debug("pair() not available on client wrapper")
                except NotImplementedError:
                    _LOGGER.info("pair() not implemented — may already be bonded")
                except Exception as exc:
                    _LOGGER.warning("X180T BLE pair() failed: %s", exc)
                    raise BleakError("X180T BLE PIN bonding failed") from exc
                finally:
                    if self._pin_agent_ctx:
                        await self._pin_agent_ctx.cleanup()
                        self._pin_agent_ctx = None
            else:
                # Legacy PIN gateways authenticate at the GATT application layer
                # via TEA key exchange (UNLOCK_STATUS/KEY), so no SMP bond is
                # requested up front — on the gateways this was written against,
                # calling pair() fails immediately.
                #
                # Some units do require an encrypted link and answer those reads
                # with ATT error 5 (insufficient authentication).  The PIN agent
                # is therefore left REGISTERED through authentication so BlueZ
                # can answer a passkey request if the gateway demands a bond;
                # _authenticate_step1 bonds and retries on error 5.  Tearing the
                # agent down here left nothing to answer that request, so the
                # bond could never form and the gateway dropped the link.
                _LOGGER.info(
                    "PIN gateway %s — authenticating via GATT TEA "
                    "(PIN agent kept registered in case a bond is required)",
                    self.address,
                )

        await asyncio.sleep(0.5)

        # ── Enumerate services (diagnostic) ───────────────────────────
        try:
            services = await self._discover_services(client, attempts=3, delay=0.25)

            if services is not None:
                svc_list = list(services)
                svc_uuids = [s.uuid for s in svc_list]
                _LOGGER.debug("GATT services: %s", svc_uuids)
                all_char_uuids = [c.uuid for s in svc_list for c in s.characteristics]
                _LOGGER.debug("GATT characteristics: %s", all_char_uuids)
                if UNLOCK_STATUS_CHAR_UUID not in all_char_uuids:
                    _LOGGER.warning(
                        "GATT discovery missing UNLOCK_STATUS (%s)",
                        UNLOCK_STATUS_CHAR_UUID,
                    )
                if CAN_WRITE_CHAR_UUID not in all_char_uuids:
                    # CAN_WRITE belongs to the IDS-CAN service set; a MyRvLink
                    # gateway legitimately has none.  Only worth a warning when
                    # UNLOCK_STATUS is missing too (neither protocol present).
                    if UNLOCK_STATUS_CHAR_UUID in all_char_uuids:
                        _LOGGER.debug(
                            "No CAN_WRITE (%s) — MyRvLink gateway, expected",
                            CAN_WRITE_CHAR_UUID,
                        )
                    else:
                        _LOGGER.warning(
                            "GATT discovery missing CAN_WRITE (%s)",
                            CAN_WRITE_CHAR_UUID,
                        )
                # Check for CAN_WRITE and UNLOCK_STATUS to identify gateway protocol
                _has_unlock_status = False
                for svc in svc_list:
                    for char in svc.characteristics:
                        if char.uuid == CAN_WRITE_CHAR_UUID:
                            self._has_can_write = True
                            _LOGGER.debug("CAN_WRITE characteristic available")
                        if char.uuid == UNLOCK_STATUS_CHAR_UUID:
                            _has_unlock_status = True
                # CAN-only gateways expose CAN service but no MyRvLink AUTH service.
                # X180T exposes the key/seed auth service as well, but official
                # app still routes it through the CAN-BLE adapter.
                if self._has_can_write and (not _has_unlock_status or self.is_x180t_gateway):
                    self._is_can_ble = True
                    _LOGGER.info(
                        "CAN BLE gateway detected%s — will use IDS-CAN BLE path",
                        " (X180T)" if self.is_x180t_gateway else " (no UNLOCK_STATUS)",
                    )
                if (
                    services is not None
                    and hasattr(client, "get_services")
                    and (
                        UNLOCK_STATUS_CHAR_UUID not in all_char_uuids
                        or CAN_WRITE_CHAR_UUID not in all_char_uuids
                    )
                ):
                    _LOGGER.info(
                        "GATT discovery incomplete; retrying service discovery"
                    )
                    await asyncio.sleep(0.35)
                    services = await self._discover_services(client, attempts=2, delay=0.25)
                    if services is not None:
                        svc_list = list(services)
                        all_char_uuids = [c.uuid for s in svc_list for c in s.characteristics]
                        if UNLOCK_STATUS_CHAR_UUID not in all_char_uuids:
                            _LOGGER.warning(
                                "GATT discovery still missing UNLOCK_STATUS after retry (%s)",
                                UNLOCK_STATUS_CHAR_UUID,
                            )
                        if CAN_WRITE_CHAR_UUID not in all_char_uuids:
                            _LOGGER.warning(
                                "GATT discovery still missing CAN_WRITE after retry (%s)",
                                CAN_WRITE_CHAR_UUID,
                            )
            else:
                _LOGGER.warning("No GATT services discovered")
        except Exception as exc:
            _LOGGER.warning("Failed to enumerate services: %s", exc)

        if self.is_x180t_gateway:
            self._is_can_ble = True

        if self._is_can_ble:
            # ── CAN-only path ──────────────────────────────────────────
            await self._authenticate_can_ble(client)
        else:
            # ── Step 1: Data Service Auth ─────────────────────────────────
            self._attempt_reached_step1 = True
            await self._authenticate_step1(client)

            await asyncio.sleep(NOTIFICATION_ENABLE_DELAY)

            # ── Enable notifications ──────────────────────────────────────
            await self._enable_notifications(client)

        # The PIN agent is only needed in case authentication required a bond.
        # Release it here so it covers both transports — the CAN path never
        # reaches the Step 1 branch, and leaving an agent registered for the
        # whole session is not something to do by accident.
        if self._pin_agent_ctx:
            await self._pin_agent_ctx.cleanup()
            self._pin_agent_ctx = None

        _LOGGER.debug("OneControl %s — notifications enabled, waiting for SEED", self.address)

        # For non-PIN gateways authenticated in step 1, start the heartbeat now.
        # PIN gateways become authenticated in _authenticate_step2 after the
        # SEED handshake.  Query bootstrap and heartbeat start after GatewayInfo
        # so startup commands stay serialized.

        # ── Persist bonded source ─────────────────────────────────────
        # Only persist when authentication actually succeeded so that a failed
        # pairing attempt doesn't lock future connects to the wrong adapter.
        # For PIN gateways the bond is only valid when D-Bus pairing completed
        # (_pin_dbus_succeeded).  For non-PIN gateways, step 1 auth is enough.
        _pairing_ok = self._authenticated
        if self._current_connect_source is not None and _pairing_ok:
            stored_source = self.entry.options.get(CONF_BONDED_SOURCE)
            if stored_source != self._current_connect_source:
                _LOGGER.info(
                    "Persisting bonded source %s for %s (was %s)",
                    self._current_connect_source, self.address, stored_source,
                )
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    options={
                        **self.entry.options,
                        CONF_BONDED_SOURCE: self._current_connect_source,
                    },
                )

        # MyRvLink: make sure the gateway actually talks on this link.  The
        # CAN BLE path has its own keepalive with stall detection.
        if not self._is_can_ble:
            self.hass.async_create_background_task(
                self._first_frame_watchdog(client, time.monotonic()),
                f"ha_onecontrol_first_frame_{self._instance_tag}",
            )

    async def _first_frame_watchdog(self, client: BleakClient, started: float) -> None:
        """Drop a link that has produced no frame _FIRST_FRAME_TIMEOUT_S after connecting.

        The heartbeat (the only other stale-data check) starts only after the
        gateway has answered, so a link whose notifications never arrive would
        otherwise sit "connected" with every entity unavailable until restart.
        """
        await asyncio.sleep(_FIRST_FRAME_TIMEOUT_S)
        if self._closed or self._client is not client or not self._connected:
            return
        if self._last_frame_time >= started:
            return
        _LOGGER.warning(
            "No data from %s within %.0fs of connecting — dropping the link and "
            "reconnecting",
            self.address,
            _FIRST_FRAME_TIMEOUT_S,
        )
        await self._drop_stalled_link(client)

    async def _discover_services(
        self,
        client: BleakClient,
        attempts: int = 3,
        delay: float = 0.25,
        required_char_uuids: list[str] | None = None,
    ):
        """Discover GATT services, retrying if discovery is incomplete.

        If required_char_uuids is provided, discovery only succeeds when all
        listed characteristics are present.
        """
        if not hasattr(client, "get_services"):
            try:
                return client.services
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("GATT service discovery fallback failed: %s", exc)
                return None

        services = None
        for attempt in range(1, attempts + 1):
            try:
                _LOGGER.debug(
                    "GATT service discovery attempt %d/%d", attempt, attempts
                )
                services = await client.get_services()
                if services is None or not list(services):
                    _LOGGER.debug("GATT service discovery returned no services")
                else:
                    if required_char_uuids:
                        all_char_uuids = [
                            char.uuid
                            for svc in services
                            for char in svc.characteristics
                        ]
                        missing = [
                            uuid for uuid in required_char_uuids if uuid not in all_char_uuids
                        ]
                        if not missing:
                            return services
                        _LOGGER.debug(
                            "GATT discovery attempt %d missing required characteristics: %s",
                            attempt,
                            missing,
                        )
                    else:
                        return services
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "GATT service discovery attempt %d failed: %s", attempt, exc
                )
            if attempt < attempts:
                await asyncio.sleep(delay)

        if services is not None and required_char_uuids:
            all_char_uuids = [
                char.uuid
                for svc in services
                for char in svc.characteristics
            ]
            missing = [
                uuid for uuid in required_char_uuids if uuid not in all_char_uuids
            ]
            if missing:
                _LOGGER.warning(
                    "GATT discovery missing required characteristics after %d attempts: %s",
                    attempts,
                    missing,
                )
        elif services is None:
            _LOGGER.debug(
                "GATT discovery yielded no services after %d attempts", attempts
            )

        try:
            return client.services
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("GATT service discovery fallback failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # CAN BLE gateway path (Unity XZ and similar IDS-CAN-only devices)
    # ------------------------------------------------------------------

    async def _authenticate_can_ble(self, client: BleakClient) -> None:
        """Authenticate a CAN-only gateway and subscribe to IDS-CAN frames.

        1. Try official CAN-BLE key/seed unlock (chars 00000012/00000013) when present.
        2. Read PASSWORD_UNLOCK (char 00000005): if locked, write gateway_pin as UTF-8.
        3. Subscribe CAN_READ (char 00000002) to receive inbound IDS-CAN frames.
          4. Mark authenticated and optionally send one DEVICE_ID broadcast when
              no devices are known yet.
        """
        _LOGGER.info("CAN BLE gateway %s — starting IDS-CAN authentication", self.address)

        # --- Official CAN-BLE key/seed unlock ---
        # Ensure services are discovered before reading the auth characteristics.
        required_char_uuids = [
            UNLOCK_STATUS_CHAR_UUID,
            KEY_CHAR_UUID,
            CAN_WRITE_CHAR_UUID,
        ]
        services = await self._discover_services(
            client,
            attempts=6,
            delay=0.35,
            required_char_uuids=required_char_uuids,
        )

        if services is None:
            _LOGGER.debug("CAN BLE: no GATT services available before unlock")
            char_uuids = []
        else:
            try:
                svc_list = list(services)
                _LOGGER.debug("CAN BLE: discovered %d services before unlock", len(svc_list))
                char_uuids = [char.uuid for svc in svc_list for char in svc.characteristics]
                _LOGGER.debug(
                    "CAN BLE: discovered characteristics before unlock: %s",
                    char_uuids,
                )
                if UNLOCK_STATUS_CHAR_UUID not in char_uuids:
                    _LOGGER.warning(
                        "CAN BLE: UNLOCK_STATUS characteristic %s not discovered before unlock",
                        UNLOCK_STATUS_CHAR_UUID,
                    )
                if KEY_CHAR_UUID not in char_uuids:
                    _LOGGER.warning(
                        "CAN BLE: KEY characteristic %s not discovered before unlock",
                        KEY_CHAR_UUID,
                    )
                if CAN_WRITE_CHAR_UUID not in char_uuids:
                    _LOGGER.warning(
                        "CAN BLE: CAN_WRITE characteristic %s not discovered before unlock",
                        CAN_WRITE_CHAR_UUID,
                    )
            except Exception as exc:
                _LOGGER.warning("CAN BLE: failed to enumerate services before unlock: %s", exc)
                char_uuids = []

        if services is None or any(uuid not in char_uuids for uuid in required_char_uuids):
            _LOGGER.warning(
                "CAN BLE: required service discovery incomplete, retrying after delay"
            )
            await asyncio.sleep(1.0)
            services = await self._discover_services(
                client,
                attempts=3,
                delay=0.5,
                required_char_uuids=required_char_uuids,
            )
            if services is not None:
                try:
                    svc_list = list(services)
                    char_uuids = [char.uuid for svc in svc_list for char in svc.characteristics]
                    _LOGGER.debug(
                        "CAN BLE: discovered characteristics after retry: %s",
                        char_uuids,
                    )
                except Exception:
                    pass

        unlock_success = False
        try:
            try:
                seed_data = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
            except BleakError as exc:
                _LOGGER.warning(
                    "CAN BLE: failed to read UNLOCK_STATUS before unlock (%s); retrying service discovery",
                    exc,
                )
                if hasattr(client, "get_services"):
                    await asyncio.sleep(0.5)
                    await self._discover_services(client, attempts=2, delay=0.25)
                seed_data = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)

            _LOGGER.warning(
                "CAN BLE: unlock seed_data=%s",
                seed_data.hex() if isinstance(seed_data, (bytes, bytearray)) else str(seed_data),
            )
            if seed_data.lower() == b"unlocked":
                _LOGGER.debug("CAN BLE: key/seed unlock already verified")
                unlock_success = True
            elif len(seed_data) >= 4:
                seed = bytes(seed_data[:4])
                cipher = X180T_KEY_SEED_CIPHER if self.is_x180t_gateway else CAN_BLE_KEY_SEED_CIPHER
                key = calculate_can_ble_key_seed_key(seed, cipher)
                _LOGGER.warning("CAN BLE: key/seed unlock seed=%s key=%s", seed.hex(), key.hex())
                await client.write_gatt_char(KEY_CHAR_UUID, key, response=True)
                await asyncio.sleep(0.5)
                verify = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
                _LOGGER.warning("CAN BLE: key/seed unlock verify=%s", verify.hex())
                # Only accept explicit unlocked status values to avoid false positives
                # from textual or status-style responses.
                if verify.lower() == b"unlocked" or verify == b"\x01":
                    unlock_success = True
                    _LOGGER.warning("CAN BLE: key/seed unlock successful")
                else:
                    _LOGGER.warning("CAN BLE: key/seed unlock failed — verify=%s", verify.hex())
            else:
                _LOGGER.debug("CAN BLE: key/seed unlock seed unavailable: %s", seed_data.hex())
        except BleakError as exc:
            _LOGGER.warning("CAN BLE: key/seed unlock not available (%s)", exc)
        except Exception as exc:
            _LOGGER.warning("CAN BLE: key/seed unlock failed (%s) — proceeding", exc)

        # For X180T gateways, key/seed unlock is required
        if self.is_x180t_gateway and not unlock_success:
            raise BleakError("X180T CAN BLE key/seed unlock failed")

        # --- Gateway protocol version ---
        # Official app selects session strategy from this value:
        # V1 => IdsCanSessionManagerAuto (no explicit seed/key), V2/V2_D => explicit session open.
        try:
            version_data = bytes(await client.read_gatt_char(CAN_VERSION_CHAR_UUID))
            decoded_version = _official_can_ble_gateway_version_from_part(version_data)
            self._can_ble_gateway_version = decoded_version
            _LOGGER.info(
                "CAN BLE: software part/version char=%s official_gateway_version=%s",
                version_data.hex(),
                decoded_version,
            )
        except BleakError as exc:
            _LOGGER.debug(
                "CAN BLE: software part/version char unavailable (%s); gateway_version remains %s",
                exc,
                self._can_ble_gateway_version,
            )
        except Exception as exc:
            _LOGGER.warning("CAN BLE: software part/version decode failed (%s)", exc)

        # --- PIN unlock ---
        # Skip PASSWORD_UNLOCK for X180T gateways as they use key/seed unlock only
        if not self.is_x180t_gateway:
            try:
                lock_data = await client.read_gatt_char(PASSWORD_UNLOCK_CHAR_UUID)
                locked = len(lock_data) == 0 or lock_data[0] == 0x00
                _LOGGER.debug(
                    "CAN BLE: PASSWORD_UNLOCK read = %s (locked=%s)", lock_data.hex(), locked
                )
                if locked:
                    pin_bytes = self.gateway_pin.encode("utf-8")
                    _LOGGER.debug("CAN BLE: writing gateway PIN to PASSWORD_UNLOCK")

                    unlock_ok = False
                    verify = b""
                    for attempt in range(2):
                        await client.write_gatt_char(
                            PASSWORD_UNLOCK_CHAR_UUID, pin_bytes, response=False
                        )
                        await asyncio.sleep(1.0)
                        verify = await client.read_gatt_char(PASSWORD_UNLOCK_CHAR_UUID)
                        if len(verify) > 0 and verify[0] != 0x00:
                            unlock_ok = True
                            break
                        if attempt == 0:
                            _LOGGER.warning(
                                "CAN BLE: PIN unlock verify still locked (%s), retrying write",
                                verify.hex(),
                            )

                    if unlock_ok:
                        _LOGGER.debug(
                            "CAN BLE: PIN unlock verified = %s", verify.hex()
                        )
                    else:
                        raise BleakError(
                            f"CAN BLE unlock failed — verify={verify.hex() or 'empty'}"
                        )
            except BleakError as exc:
                _LOGGER.warning(
                    "CAN BLE: PASSWORD_UNLOCK char not accessible (%s) — proceeding", exc
                )

        if self._can_ble_gateway_version == "Unknown":
            try:
                version_data = bytes(await client.read_gatt_char(CAN_VERSION_CHAR_UUID))
                decoded_version = _official_can_ble_gateway_version_from_part(version_data)
                self._can_ble_gateway_version = decoded_version
                _LOGGER.debug(
                    "CAN BLE: post-unlock software part/version char=%s official_gateway_version=%s",
                    version_data.hex(),
                    decoded_version,
                )
            except BleakError as exc:
                _LOGGER.info(
                    "CAN BLE: post-unlock software part/version char unavailable (%s); gateway_version remains %s",
                    exc,
                    self._can_ble_gateway_version,
                )
            except Exception as exc:
                _LOGGER.warning("CAN BLE: post-unlock software part/version decode failed (%s)", exc)

        # --- Subscribe CAN_READ for inbound frames ---
        try:
            await client.start_notify(CAN_READ_CHAR_UUID, self._on_can_read)
            _LOGGER.warning("CAN BLE: subscribed to CAN_READ (%s)", CAN_READ_CHAR_UUID)
            await asyncio.sleep(0.1)  # Brief delay to allow subscription to settle
            
            # Try reading one CAN_READ byte to verify subscription is active
            try:
                test_read = await client.read_gatt_char(CAN_READ_CHAR_UUID)
                _LOGGER.warning("CAN BLE: CAN_READ subscription verified (test read: %d bytes)", len(test_read))
            except Exception as read_exc:
                _LOGGER.warning("CAN BLE: CAN_READ test read not available: %s (normal for notify-only)", read_exc)
        except BleakError as exc:
            _LOGGER.warning("CAN BLE: could not subscribe CAN_READ: %s", exc)
            self._can_read_subscribed = False
            raise BleakError("CAN BLE authentication failed before CAN_READ subscribe") from exc

        self._authenticated = True
        self._last_event_time = time.monotonic()
        self._can_ble_confirmed = True
        self._can_read_subscribed = True  # auth complete; live relay commands now safe
        self.async_set_updated_data(self._build_data())
        _LOGGER.info("CAN BLE gateway %s — authenticated", self.address)

        # Small gap so GATT notifications settle before writing
        await asyncio.sleep(0.2)

        # Official IDS-CAN adapters enable a LocalHost, wait for the bus to settle,
        # claim an unused source address with a NETWORK broadcast, then use that
        # claimed address for session and command traffic.  Without this, devices
        # may ignore session requests from an unknown source.
        await self._claim_can_local_host_address(client)

        # --- Flush any commands queued while gateway was between connections ---
        await self._flush_can_commands(client)

        # --- Kick off discovery and start link keepalive ---
        # Send immediate discovery to establish baseline connection and trigger first response
        await self._send_can_device_discovery(client)
        _LOGGER.debug("CAN BLE: initial device discovery sent")
        
        # Ensure any old keepalive task is cancelled
        if self._can_keepalive_task and not self._can_keepalive_task.done():
            self._can_keepalive_task.cancel()
        
        # Start keepalive loop which will send periodic discovery frames
        self._can_keepalive_task = self.hass.async_create_background_task(
            self._can_keepalive_loop(client), name="ha_onecontrol_can_keepalive"
        )
        _LOGGER.debug("CAN BLE: keepalive loop started for persistent connection")
        # Reap sessions owed from a previous link: the device keeps a session
        # open after the link drops, so a reconnect is the first chance to close it.
        self._start_rc_session_janitor()


    def _on_can_read(
        self, characteristic: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle a CAN_READ notification — decode V2 BLE wrapper and dispatch entity events.

        V2 BLE frame types (byte 0):
          0x01 = Packed  → NETWORK + DEVICE_ID + DEVICE_STATUS + FakeCircuitID
          0x02 = ElevenBit → one 11-bit IDS-CAN frame
          0x03 = TwentyNineBit → one 29-bit IDS-CAN frame
        All other values: try V1 raw IDS-CAN parse directly.
        """
        if self._closed:
            return
        raw = bytes(data)
        # Update last event time for keepalive tracking
        self._last_event_time = time.monotonic()
        if len(raw) > 0:
            _LOGGER.debug("CAN RX raw (%d bytes, type=0x%02X): %s", len(raw), raw[0] if raw else 0, raw.hex())
        can_frames = _decode_v2_ble_can_frames(raw)
        if not can_frames:
            # V1 or unrecognised — try raw parse
            wire = parse_ids_can_wire_frame(raw)
            if wire is None:
                _LOGGER.warning("CAN RX: unrecognised frame %s", raw.hex())
                return
            if self._can_ble_gateway_version == "Unknown":
                self._can_ble_gateway_version = "V1"
                _LOGGER.info(
                    "CAN BLE: inferred official_gateway_version=V1 from raw CAN_READ notification"
                )
            can_frames = [raw]
        for can_frame in can_frames:
            wire = parse_ids_can_wire_frame(can_frame)
            if wire is None:
                continue
            decoded = decode_ids_can_payload(wire)
            if wire.message_type == 0x07:
                self._can_time_source = wire.source_address & 0xFF
            if self._rc_session_seed_future is not None or self._rc_session_key_future is not None:
                _LOGGER.debug(
                    "CAN BLE: SESSION_WAIT RX mt=0x%02X src=0x%02X tgt=%s mdata=%s payload=%s",
                    wire.message_type,
                    wire.source_address,
                    f"0x{wire.target_address:02X}" if wire.target_address is not None else "N/A",
                    f"0x{wire.message_data:02X}" if wire.message_data is not None else "N/A",
                    wire.payload.hex(),
                )
            _LOGGER.debug(
                "PACKET RX IDS mt=0x%02X(%s) src=0x%02X tgt=%s mdata=%s dlc=%d payload=%s%s",
                wire.message_type,
                ids_can_message_type_name(wire.message_type),
                wire.source_address,
                f"0x{wire.target_address:02X}" if wire.target_address is not None else "N/A",
                f"0x{wire.message_data:02X}" if wire.message_data is not None else "N/A",
                wire.dlc,
                wire.payload.hex(),
                format_ids_can_payload(decoded),
            )
            # Learn controller source only from extended request/command traffic.
            # DEVICE_STATUS/NETWORK source addresses are often endpoint devices,
            # not the host-side controller address used for outgoing requests.
            if (
                wire.is_extended
                and decoded is not None
                and decoded.kind in {"request", "command"}
                and not self._can_local_host_claimed
            ):
                learned_source = wire.source_address & 0xFF
                if learned_source != self._gateway_can_address:
                    _LOGGER.info(
                        "CAN BLE: controller source learned from bus traffic 0x%02X -> 0x%02X",
                        self._gateway_can_address,
                        learned_source,
                    )
                    self._gateway_can_address = learned_source
            if wire.message_type >= 0x80:
                _LOGGER.debug(
                    "CAN BLE: EXT RX mt=0x%02X src=0x%02X tgt=%s mdata=%s payload=%s",
                    wire.message_type,
                    wire.source_address,
                    f"0x{wire.target_address:02X}" if wire.target_address is not None else "N/A",
                    f"0x{wire.message_data:02X}" if wire.message_data is not None else "N/A",
                    wire.payload.hex(),
                )
            # Session RESPONSE frames are handled separately; do not dispatch
            # as entity events.
            if wire.message_type == 0x81 and wire.message_data in (0x42, 0x43, 0x44, 0x45):
                _LOGGER.debug(
                    "CAN BLE: SESSION_RESPONSE rx src=0x%02X dst=0x%02X mdata=0x%02X payload=%s",
                    wire.source_address,
                    wire.target_address or 0,
                    wire.message_data or 0,
                    wire.payload.hex(),
                )
                self._handle_session_response(wire)
                continue
            self._dispatch_can_entity(wire, decoded)

    def _is_can_tank_device_name(self, device_name: str) -> bool:
        lower_name = device_name.lower()
        return (
            " tank" in lower_name
            and "valve" not in lower_name
            and "heater" not in lower_name
            and "sensor" not in lower_name
        )

    def _is_can_cover_device_name(self, device_name: str) -> bool:
        lower_name = device_name.lower()
        return (
            ("awning" in lower_name or "slide" in lower_name or "cover" in lower_name)
            and "light" not in lower_name
            and "sensor" not in lower_name
            and "fan" not in lower_name
            and "door" not in lower_name
        )

    def _dispatch_can_entity(
        self,
        wire: "IdsCanWireFrame",
        decoded: "IdsCanDecodedPayload | None",
    ) -> None:
        """Map DEVICE_ID and DEVICE_STATUS IDS-CAN frames to HA entity state.

        DEVICE_ID (mt=0x02): cache device_type and populate device_names so
            entity platforms can display a human-readable label.
        DEVICE_STATUS (mt=0x03): construct a CoverStatus or RelayStatus and
            fire the coordinator event callbacks so cover/sensor platforms
            create or update their entities.

        Convention: table_id=0, device_id=source_address (IDS-CAN bus has no
        table concept; each gateway coordinator is a single-bus instance).
        """
        mt = wire.message_type
        src = wire.source_address

        if mt == 0x00 and decoded is not None:  # NETWORK — per-node status heartbeat
            # Every node on the IDS-CAN bus broadcasts a NETWORK frame carrying
            # its OWN protocol version and lockout bits (the frame's source is
            # an endpoint device, not the gateway).  Overwriting gateway-level
            # state from each frame made the Protocol Version sensor flap
            # between every node's value many times a second.  Instead, record
            # per source and aggregate:
            #   * lockout  = MAX across nodes — the coach is in lockout if ANY
            #     node reports it.
            #   * protocol = MAX observed on the bus — a stable value; the coach
            #     gateway is the highest-versioned node in practice.
            # Only push a coordinator update when an aggregate actually changes,
            # so unchanged heartbeats don't churn HA state / the recorder.
            proto = int(decoded.fields.get("protocol_version", 0))
            lockout = int(decoded.fields.get("in_motion_lockout_level", 0))
            self._can_protocol_by_source[src] = proto
            self._can_lockout_by_source[src] = lockout

            agg_proto = max(self._can_protocol_by_source.values())
            agg_lockout = max(self._can_lockout_by_source.values())
            device_count = max(
                int(decoded.fields.get("device_count", 0)),
                len(self._can_device_types),
            )

            changed = (
                self.system_lockout_level != agg_lockout
                or self.gateway_info is None
                or self.gateway_info.protocol_version != agg_proto
                or self.gateway_info.device_count != device_count
            )

            self.system_lockout_level = agg_lockout
            self.gateway_info = GatewayInformation(
                protocol_version=agg_proto,
                table_id=0,
                device_count=device_count,
            )
            self._last_event_time = time.monotonic()
            if changed:
                _LOGGER.debug(
                    "CAN BLE: gateway info updated — %d sources discovered, %d invalid Function 0x0000 sources, reported device_count=%s",
                    len(self._can_device_types),
                    len(self._invalid_can_sources),
                    self.gateway_info.device_count,
                )
                self.async_set_updated_data(self._build_data())
            return

        if mt == 0x02 and decoded is not None:  # DEVICE_ID
            dev_type = int(decoded.fields.get("device_type", 0))
            function_name = int(decoded.fields.get("function_name", 0))
            self._can_device_types[src] = dev_type
            if function_name == 0:
                if dev_type not in {10, 30, 33}:
                    self._invalid_can_sources.add(src)
                    _LOGGER.debug(
                        "Seen invalid DEVICE_ID source 0x%02X with function 0x0000; counting it but ignoring state updates",
                        src,
                    )
                else:
                    _LOGGER.debug(
                        "Seen DEVICE_ID source 0x%02X with function 0x0000 but known device_type=%d; allowing state updates",
                        src,
                        dev_type,
                    )
            else:
                label = str(decoded.fields.get("function_label", f"Device 0x{src:02X}"))
                self.device_names[_device_key(0, src)] = label
            # If gateway info is present, keep the authoritative device count from the gateway
            if self.gateway_info is not None:
                device_count = max(self.gateway_info.device_count, len(self._can_device_types))
                if device_count == self.gateway_info.device_count:
                    return
                self.gateway_info = GatewayInformation(
                    protocol_version=self.gateway_info.protocol_version,
                    table_id=0,
                    device_count=device_count,
                )
                _LOGGER.debug(
                    "CAN BLE: gateway device count refreshed — discovered=%d sources, invalid Function 0x0000 sources=%d, effective device_count=%d",
                    len(self._can_device_types),
                    len(self._invalid_can_sources),
                    self.gateway_info.device_count,
                )
            return

        if mt != 0x03:  # only DEVICE_STATUS triggers entity updates
            return

        if src in self._invalid_can_sources:
            dev_type = self._can_device_types.get(src)
            if dev_type not in {10, 30, 33}:
                _LOGGER.debug(
                    "Ignoring DEVICE_STATUS from invalid source 0x%02X (Function 0x0000)",
                    src,
                )
                return
            _LOGGER.debug(
                "Processing DEVICE_STATUS from invalid source 0x%02X because device_type=%s is supported",
                src,
                dev_type,
            )

        payload = wire.payload
        if len(payload) < 1:
            return

        dev_type = self._can_device_types.get(src)
        device_name = self.device_name(0, src)

        is_cover_name = self._is_can_cover_device_name(device_name)
        if dev_type in _CAN_HBRIDGE_DEVICE_TYPES:
            pass
        elif dev_type == 10:
            # Tank devices report status directly and do not need cover/relay mapping.
            pass
        elif dev_type == 30:
            if is_cover_name and payload[0] in _COVER_STATE_STATUS_BYTES:
                dev_type = 33
        elif is_cover_name and payload[0] in _COVER_STATE_STATUS_BYTES:
            dev_type = 33
        else:
            return

        key = _device_key(0, src)
        event: CoverStatus | RelayStatus | TankLevel | None = None
        if self._is_can_tank_device_name(device_name) or dev_type == 10:
            raw_level = payload[0] if len(payload) >= 1 else 0x00
            level_pct = max(0, min(100, raw_level))
            event = TankLevel(table_id=0, device_id=src, level=level_pct)
            if is_valid_device_id(src):
                self.tanks[key] = event
                _LOGGER.debug(
                    "CAN BLE: stored tank %s level=%d%% name=%s payload=%s",
                    key,
                    level_pct,
                    device_name,
                    payload.hex(),
                )
            else:
                _LOGGER.debug("Skipping TankLevel with invalid device_id=0x%02x", src)

        elif dev_type in _CAN_HBRIDGE_DEVICE_TYPES:
            status = payload[0] if len(payload) >= 1 else 0xC0
            pos: int | None = payload[1] if len(payload) >= 2 else None
            if pos == 0xFF:
                pos = None
            event = CoverStatus(table_id=0, device_id=src, status=status, position=pos)
            if is_valid_device_id(src):
                prev = self.covers.get(key)
                self.covers[key] = event
                if prev is None or prev.status != status:
                    _LOGGER.info(
                        "CAN BLE: cover DEVICE_STATUS device=0x%02X status=0x%02X (was %s) pos=%s payload=%s",
                        src,
                        status,
                        "None" if prev is None else f"0x{prev.status:02X}",
                        pos,
                        payload.hex(),
                    )

        elif dev_type == 30:  # Relay (light, switch)
            status_byte = payload[0] if len(payload) >= 1 else 0x00
            is_on = (status_byte & 0x0F) == 0x01
            event = RelayStatus(
                table_id=0, device_id=src, is_on=is_on, status_byte=status_byte
            )
            if is_valid_device_id(src):
                self.relays[key] = event

        if event is not None:
            self._last_event_time = time.monotonic()
            for cb in self._event_callbacks:
                try:
                    cb(event)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Error in CAN entity callback")
            self.async_set_updated_data(self._build_data())

    async def _send_can_device_discovery(self, client: BleakClient) -> None:
        """Broadcast a DEVICE_ID REQUEST to enumerate all devices on the IDS-CAN bus."""
        try:
            # REQUEST (0x80) + DEVICE_ID (0x02) broadcast to 0xFF, no payload
            frame = compose_ids_can_extended_wire_frame(
                message_type=0x80,
                source_address=self._gateway_can_address,
                target_address=0xFF,  # broadcast
                message_data=0x02,   # DEVICE_ID
                payload=b"",
            )
            await self._write_can_frame(client, frame, label="DEVICE_ID discovery")
            _LOGGER.debug(
                "CAN BLE: sent DEVICE_ID broadcast (%s)", frame.hex()
            )
        except Exception as exc:
            _LOGGER.warning("CAN BLE: failed to send device discovery: %s", exc)

    async def _send_can_keepalive_status(self, client: BleakClient) -> None:
        """Send a DEVICE_STATUS message as keepalive to maintain CAN BLE connection."""
        try:
            source = self._gateway_can_address & 0xFF
            frame = compose_ids_can_standard_wire_frame(
                message_type=0x03,  # DEVICE_STATUS
                source_address=source,
                payload=b"",
            )
            await self._write_can_frame(client, frame, label="DEVICE_STATUS keepalive")
            _LOGGER.debug("CAN BLE: sent DEVICE_STATUS keepalive from 0x%02X", source)
        except Exception as exc:
            _LOGGER.warning("CAN BLE: failed to send keepalive status: %s", exc)

    def _choose_can_local_host_address(self) -> int:
        """Choose a likely-unused IDS-CAN local host address.

        Official ``AddressDetectManager`` keeps a randomized list of all valid
        device addresses and returns the next one not seen during the initial
        one-second listen window.  Do not prefer 0xFA or a learned controller
        source; those may be real/reserved on some coaches.
        """
        observed = set(self._can_device_types.keys())
        if self._can_time_source is not None:
            observed.add(self._can_time_source & 0xFF)
        candidates = [candidate for candidate in range(0x01, 0xFF) if candidate not in observed]
        if candidates:
            seed = hashlib.sha256(self._can_local_host_mac + self.address.encode("utf-8")).digest()
            start = int.from_bytes(seed[:2], "big") % len(candidates)
            for offset in range(len(candidates)):
                candidate = candidates[(start + offset) % len(candidates)]
                if candidate not in (0x00, 0xFF):
                    return candidate
        for candidate in range(0x01, 0xFF):
            if candidate not in (0x00, 0xFF):
                return candidate
        return 0xFA

    async def _claim_can_local_host_address(self, client: BleakClient) -> None:
        """Claim the HA local host IDS-CAN source address like official LocalDevice."""
        if self._can_local_host_claimed:
            return
        # Official AddressDetectManager listens for one second before choosing.
        await asyncio.sleep(1.05)
        claimed = self._choose_can_local_host_address()
        self._gateway_can_address = claimed

        claim_payload = bytes([claimed, 0x12]) + self._can_local_host_mac
        claim_frame = compose_ids_can_standard_wire_frame(
            message_type=0x00,  # NETWORK
            source_address=0xFF,  # ADDRESS.BROADCAST during address claim
            payload=claim_payload,
        )
        _LOGGER.info(
            "CAN BLE: LocalHost address-claim addr=0x%02X mac=%s frame=%s",
            claimed,
            self._can_local_host_mac.hex(),
            claim_frame.hex(),
        )
        await self._write_can_frame(client, claim_frame, label="LocalHost ADDRESS_CLAIM")

        # Wait out the official 1s claim window, then advertise as online from
        # the claimed source.  Payload [status=0, version=0x12, mac6] mirrors
        # LocalDevice.TransmitNetworkMessage().
        await asyncio.sleep(1.05)
        online_frame = compose_ids_can_standard_wire_frame(
            message_type=0x00,
            source_address=claimed,
            payload=bytes([0x00, 0x12]) + self._can_local_host_mac,
        )
        _LOGGER.info(
            "CAN BLE: LocalHost NETWORK online addr=0x%02X frame=%s",
            claimed,
            online_frame.hex(),
        )
        await self._write_can_frame(client, online_frame, label="LocalHost NETWORK")
        self._can_local_host_claimed = True

        # Official LocalDevice does not stop at address claim. Once online,
        # its background task advertises the app-side LocalHost identity on
        # the CAN bus before command traffic: NETWORK, PRODUCT_STATUS,
        # DEVICE_ID, CIRCUIT_ID, and DEVICE_STATUS.  Some devices appear to
        # gate REMOTE_CONTROL acceptance on this LocalHost identity being
        # known, not just on the final COMMAND frame being correctly encoded.
        await self._advertise_can_local_host_identity(
            client, reason="post-claim", force=True
        )

    async def _advertise_can_local_host_identity(
        self, client: BleakClient, *, reason: str, force: bool = False
    ) -> None:
        """Advertise HA's IDS-CAN LocalHost like official app LocalDevice.

        Official app LocalHost is an Android mobile app IDS-CAN device:
        PRODUCT_ID=46 (OneControl Android Mobile App), DEVICE_TYPE=22
        (ANDROID_MOBILE_DEVICE), FUNCTION_NAME=2 (MYRV_TABLET), function
        instance/device instance/capabilities all zero for non-touch-panel
        Android builds. Product instance tracks the claimed CAN address.
        """
        if not self._can_local_host_claimed:
            return

        now = time.monotonic()
        if not force and now - self._can_local_host_identity_last_tx < 10.0:
            return

        source = self._gateway_can_address & 0xFF
        mac = self._can_local_host_mac

        frames: list[tuple[str, bytes]] = [
            (
                "LocalHost NETWORK",
                compose_ids_can_standard_wire_frame(
                    message_type=0x00,
                    source_address=source,
                    payload=bytes([0x00, 0x12]) + mac,
                ),
            ),
            (
                "LocalHost PRODUCT_STATUS",
                compose_ids_can_standard_wire_frame(
                    message_type=0x06,
                    source_address=source,
                    payload=b"\x00",
                ),
            ),
            (
                "LocalHost DEVICE_ID",
                compose_ids_can_standard_wire_frame(
                    message_type=0x02,
                    source_address=source,
                    payload=bytes(
                        [
                            0x00,
                            ONECONTROL_ANDROID_MOBILE_APP_PRODUCT_ID,  # PRODUCT_ID 46: OneControl Android Mobile App
                            source,  # product instance == LocalProduct address
                            ANDROID_MOBILE_DEVICE_TYPE,  # DEVICE_TYPE 22: ANDROID_MOBILE_DEVICE
                            0x00,
                            0x02,  # FUNCTION_NAME 2: MYRV_TABLET
                            0x00,  # device_instance=0, function_instance=0
                            0x00,  # capabilities=0 for Android mobile app
                        ]
                    ),
                ),
            ),
            (
                "LocalHost CIRCUIT_ID",
                compose_ids_can_standard_wire_frame(
                    message_type=0x01,
                    source_address=source,
                    payload=b"\x00\x00\x00\x00",
                ),
            ),
            (
                "LocalHost DEVICE_STATUS",
                compose_ids_can_standard_wire_frame(
                    message_type=0x03,
                    source_address=source,
                    payload=b"",
                ),
            ),
        ]

        _LOGGER.debug(
            "CAN BLE: advertising official LocalHost identity reason=%s src=0x%02X mac=%s",
            reason,
            source,
            mac.hex(),
        )
        for label, frame in frames:
            await self._write_can_frame(client, frame, label=label)
            await asyncio.sleep(0.04)
        self._can_local_host_identity_last_tx = time.monotonic()

    async def _can_keepalive_loop(self, client: BleakClient) -> None:
        """Keep CAN-only BLE links active during idle windows.

        Some CAN-only gateways drop idle BLE links quickly unless periodic
        host traffic is present. Send keepalive frames every 3 seconds to keep
        the link alive and establish baseline connectivity.
        """
        try:
            # Send first keepalive immediately (no sleep) to prevent early disconnect
            if (
                self._connected
                and self._authenticated
                and self._can_read_subscribed
                and self._client is client
            ):
                _LOGGER.debug("CAN BLE: sending immediate keepalive (no delay)")
                try:
                    await self._advertise_can_local_host_identity(
                        client, reason="keepalive-initial", force=False
                    )
                    await self._send_can_device_discovery(client)
                except Exception as exc:
                    _LOGGER.warning("CAN BLE: initial keepalive failed: %s", exc)
            
            # Then enter periodic keepalive loop
            while (
                self._connected
                and self._authenticated
                and self._can_read_subscribed
                and self._client is client
            ):
                # Shorter interval (3s) to keep connection alive with periodic discovery traffic
                await asyncio.sleep(3.0)
                if not (
                    self._connected
                    and self._authenticated
                    and self._can_read_subscribed
                    and self._client is client
                ):
                    break
                # Stale-connection detection.  The X180T broadcasts every ~5-10s,
                # so 30s without any CAN event means the link has gone silent while
                # Bleak still reports it "connected" (a zombie link).  data_healthy()
                # uses the same 30s window; here we go one step further and force a
                # reconnect instead of leaving entities stuck "unavailable".
                if (
                    self._last_event_time > 0
                    and (time.monotonic() - self._last_event_time) > 30.0
                ):
                    _LOGGER.warning(
                        "CAN BLE: no events for %.0fs — connection stale, forcing reconnect",
                        time.monotonic() - self._last_event_time,
                    )
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    # disconnect() normally fires _on_disconnect -> _schedule_reconnect.
                    # If the callback didn't fire, trigger it manually so we always recover.
                    if self._connected:
                        self._on_disconnect(client)
                    break
                # Avoid interleaving broadcast keepalive traffic with
                # REMOTE_CONTROL session open/heartbeat traffic.
                if (
                    self._rc_session_seed_future is not None
                    or self._rc_session_key_future is not None
                    or self._rc_session_open
                ):
                    continue
                _LOGGER.debug("CAN BLE: keepalive tick (connected=%s authenticated=%s subscribed=%s)",
                    self._connected, self._authenticated, self._can_read_subscribed)
                try:
                    await self._advertise_can_local_host_identity(
                        client, reason="keepalive", force=False
                    )
                    await self._send_can_device_discovery(client)
                except Exception as exc:
                    _LOGGER.warning("CAN BLE: keepalive tick failed: %s", exc)
                    # Don't break; let normal disconnect handling deal with it
        except asyncio.CancelledError:
            _LOGGER.debug("CAN BLE: keepalive loop cancelled")
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("CAN BLE: keepalive loop ended due to error: %s", exc)

    async def _flush_can_commands(self, client: BleakClient) -> None:
        """Flush any relay/cover commands queued while the gateway was disconnected.

        Commands older than 30 s are discarded as stale.
        """
        _CAN_CMD_TTL = 30.0
        now = time.monotonic()
        fresh = [(frame, t, did) for frame, t, did in self._can_commands_queue if now - t < _CAN_CMD_TTL]
        stale = len(self._can_commands_queue) - len(fresh)
        self._can_commands_queue.clear()
        if stale:
            _LOGGER.debug("CAN BLE: discarded %d stale queued command(s)", stale)
        for frame, _, device_id in fresh:
            try:
                await self._advertise_can_local_host_identity(
                    client, reason="pre-queued-command", force=True
                )
                # Open/activate REMOTE_CONTROL before sending the COMMAND frame.
                if not await self._ensure_remote_control_session(client, device_id):
                    _LOGGER.warning(
                        "CAN BLE: queued COMMAND skipped — REMOTE_CONTROL activation failed for device=0x%02X gateway_version=%s",
                        device_id,
                        self._can_ble_gateway_version,
                    )
                    continue
                parsed = parse_ids_can_wire_frame(frame)
                command = parsed.message_data if parsed and parsed.message_data is not None else 0x00
                current_frame = compose_ids_can_extended_wire_frame(
                    message_type=0x82,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=command,
                    payload=b"",
                )
                _LOGGER.info(
                    "CAN BLE: flushing queued command src=0x%02X device=0x%02X frame=%s",
                    self._gateway_can_address,
                    device_id,
                    current_frame.hex(),
                )
                self._note_rc_session_command(device_id)
                await self._write_can_frame(client, current_frame, label="queued COMMAND")
                await asyncio.sleep(0.1)
            except Exception as exc:
                _LOGGER.warning("CAN BLE: failed to flush queued command: %s", exc)

    # ------------------------------------------------------------------
    # REMOTE_CONTROL session management (IDS-CAN session ID 4)
    # ------------------------------------------------------------------

    _RC_SESSION_ID = 0x0004
    _RC_SESSION_ID_HI = 0x00
    _RC_SESSION_ID_LO = 0x04

    def _handle_session_response(self, wire: "IdsCanWireFrame") -> None:
        """Dispatch IDS-CAN RESPONSE (0x81) session frames to awaiting futures.

        Called from _on_can_read for message_data values 0x42–0x45.
        """ 
        payload = wire.payload
        msg = wire.message_data

        _LOGGER.debug(
            "CAN BLE: SESSION_RX msg=0x%02X payload=%s src=0x%02X dst=0x%02X",
            msg,
            payload.hex(),
            wire.source_address,
            wire.target_address,
        )

        # Some gateways return single-byte IDS status responses for session
        # requests instead of full session payloads.
        if len(payload) == 1 and msg in (0x42, 0x43):
            status_code = payload[0] & 0xFF
            self._rc_session_last_status_code = status_code
            status_name = ids_can_response_name(status_code)
            _LOGGER.warning(
                "CAN BLE: SESSION_RESPONSE status req=0x%02X code=0x%02X(%s)",
                msg,
                status_code,
                status_name,
            )
            err = RuntimeError(
                f"session req 0x{msg:02X} rejected with 0x{status_code:02X}({status_name})"
            )
            if msg == 0x42 and self._rc_session_seed_future and not self._rc_session_seed_future.done():
                self._rc_session_seed_future.set_exception(err)
            if msg == 0x43 and self._rc_session_key_future and not self._rc_session_key_future.done():
                self._rc_session_key_future.set_exception(err)
            return

        if len(payload) < 2:
            return
        # Validate that the session ID in the payload matches REMOTE_CONTROL.
        sid = (payload[0] << 8) | payload[1]
        if sid not in (self._RC_SESSION_ID, 0x0400):
            return

        # Seed/key answers only count when they come from the device being
        # asked; anything else belongs to an earlier handshake.
        expected_src = self._rc_session_expected_src
        if (
            msg in (0x42, 0x43)
            and expected_src is not None
            and wire.source_address != expected_src
        ):
            _LOGGER.debug(
                "CAN BLE: ignoring session response 0x%02X from 0x%02X (waiting on 0x%02X)",
                msg,
                wire.source_address,
                expected_src,
            )
            return

        # [sid×2, status] is a rejection: a successful seed answer carries four
        # seed bytes and a successful key answer carries none.
        if msg in (0x42, 0x43) and len(payload) == 3 and payload[2] != 0x00:
            status_code = payload[2]
            self._rc_session_last_status_code = status_code
            status_name = ids_can_response_name(status_code)
            _LOGGER.warning(
                "CAN BLE: session req 0x%02X rejected by device 0x%02X code=0x%02X(%s)",
                msg,
                wire.source_address,
                status_code,
                status_name,
            )
            err = RuntimeError(
                f"session req 0x{msg:02X} rejected with 0x{status_code:02X}({status_name})"
            )
            future = (
                self._rc_session_seed_future if msg == 0x42 else self._rc_session_key_future
            )
            if future is not None and not future.done():
                future.set_exception(err)
            return

        if msg == 0x42:  # SESSION_REQUEST_SEED response — payload: [sid×2, seed×4]
            # Accept responses with at least 3 bytes (sid + at least 1 seed byte).
            # Some devices send truncated seed responses; pad with zeros if needed.
            if len(payload) >= 3 and self._rc_session_seed_future and not self._rc_session_seed_future.done():
                self._rc_session_sid_bytes = payload[:2]
                seed_bytes = payload[2:6]
                # Pad with zeros if seed is shorter than 4 bytes
                if len(seed_bytes) < 4:
                    seed_bytes = seed_bytes + b'\x00' * (4 - len(seed_bytes))
                seed = int.from_bytes(seed_bytes[:4], "big")
                if len(payload) > 6:
                    _LOGGER.warning(
                        "CAN BLE: SESSION_REQUEST_SEED response oversized payload=%s (len=%d), using first 6 bytes",
                        payload.hex(),
                        len(payload),
                    )
                elif len(payload) < 6:
                    _LOGGER.debug(
                        "CAN BLE: SESSION_REQUEST_SEED response truncated payload=%s (len=%d), padded to 6 bytes",
                        payload.hex(),
                        len(payload),
                    )
                _LOGGER.debug("CAN BLE: session seed rx 0x%08X", seed)
                self._rc_session_seed_future.set_result(seed)
            elif self._rc_session_seed_future and not self._rc_session_seed_future.done():
                _LOGGER.warning(
                    "CAN BLE: malformed SESSION_REQUEST_SEED response payload=%s (len=%d)",
                    payload.hex(),
                    len(payload),
                )
                self._rc_session_seed_future.set_exception(
                    RuntimeError(
                        f"malformed SESSION_REQUEST_SEED response payload={payload.hex()} len={len(payload)}"
                    )
                )

        elif msg == 0x43:  # SESSION_TRANSMIT_KEY response — payload: [sid×2] + optional extra bytes
            # Accept responses with at least 2 bytes (session ID). Some devices send extra bytes; ignore them.
            if len(payload) >= 2:
                self._rc_session_sid_bytes = payload[:2]
            if len(payload) >= 2 and self._rc_session_key_future and not self._rc_session_key_future.done():
                if len(payload) > 2:
                    _LOGGER.debug(
                        "CAN BLE: SESSION_TRANSMIT_KEY response oversized payload=%s (len=%d), using first 2 bytes",
                        payload.hex(),
                        len(payload),
                    )
                _LOGGER.debug("CAN BLE: session key confirmed — REMOTE_CONTROL session open")
                self._rc_session_key_future.set_result(None)
            elif self._rc_session_key_future and not self._rc_session_key_future.done():
                _LOGGER.warning(
                    "CAN BLE: malformed SESSION_TRANSMIT_KEY response payload=%s (len=%d)",
                    payload.hex(),
                    len(payload),
                )
                self._rc_session_key_future.set_exception(
                    RuntimeError(
                        f"malformed SESSION_TRANSMIT_KEY response payload={payload.hex()} len={len(payload)}"
                    )
                )

        elif msg in (0x44, 0x45):  # Device closing the session (heartbeat close / session end)
            reason = payload[2] if len(payload) >= 3 else None
            current = self._rc_session_target
            if current is not None and wire.source_address != current:
                # An earlier session on another device timing out must not
                # tear down (and stop heartbeating) the session in use now.
                _LOGGER.info(
                    "CAN BLE: earlier REMOTE_CONTROL session on device 0x%02X ended, reason=%s",
                    wire.source_address,
                    "n/a" if reason is None else f"0x{reason:02X}",
                )
                return
            if reason is not None:
                _LOGGER.info(
                    "CAN BLE: REMOTE_CONTROL session terminated by device 0x%02X, reason=0x%02X",
                    wire.source_address,
                    reason,
                )
            self._rc_session_open = False
            self._rc_session_target = None
            self._rc_session_sid_bytes = bytes([self._RC_SESSION_ID_HI, self._RC_SESSION_ID_LO])
            if self._rc_heartbeat_task and not self._rc_heartbeat_task.done():
                self._rc_heartbeat_task.cancel()

    async def _request_session_seed(
        self, client: BleakClient, src: int, dst: int, sid_bytes: bytes
    ) -> int | None:
        """Send one SESSION_REQUEST_SEED and return the seed, or None."""
        seed_req = compose_ids_can_extended_wire_frame(
            message_type=0x80,
            source_address=src,
            target_address=dst,
            message_data=0x42,  # SESSION_REQUEST_SEED
            payload=sid_bytes,
        )
        self._rc_session_seed_future = asyncio.get_running_loop().create_future()
        self._rc_session_expected_src = dst
        try:
            _LOGGER.debug(
                "CAN BLE: SESSION_REQUEST_SEED tx src=0x%02X dst=0x%02X sid=%s frame=%s",
                src,
                dst,
                sid_bytes.hex(),
                seed_req.hex(),
            )
            await self._write_can_frame(client, seed_req, label="SESSION_REQUEST_SEED")
            return await asyncio.wait_for(
                asyncio.shield(self._rc_session_seed_future),
                timeout=_RC_SESSION_SEED_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            _LOGGER.debug(
                "CAN BLE: SESSION_REQUEST_SEED timeout for src=0x%02X dst=0x%02X sid=%s",
                src,
                dst,
                sid_bytes.hex(),
            )
            return None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "CAN BLE: SESSION_REQUEST_SEED error for src=0x%02X dst=0x%02X sid=%s: %s",
                src,
                dst,
                sid_bytes.hex(),
                exc,
            )
            return None
        finally:
            self._rc_session_seed_future = None
            self._rc_session_expected_src = None

    async def _ensure_remote_control_session(
        self, client: BleakClient, device_id: int
    ) -> bool:
        """Open a REMOTE_CONTROL IDS-CAN session with *device_id* if not yet open.

        Protocol:
          1. Send REQUEST(0x80) msg_data=0x42 payload=[0x00, 0x04] → seed request
          2. Receive RESPONSE(0x81) msg_data=0x42 payload=[sid×2, seed×4]
          3. Encrypt seed with TEA(REMOTE_CONTROL cypher from SESSION_ID descriptors)
          4. Send REQUEST(0x80) msg_data=0x43 payload=[sid×2, key×4] → transmit key
          5. Receive RESPONSE(0x81) msg_data=0x43 payload=[sid×2] → session open
        Returns True when session is (already) open.
        """
        async with self._rc_session_lock:
            v1_gateway = self._is_can_ble_v1_gateway()
            if not v1_gateway and self._rc_session_open and self._rc_session_target == device_id:
                return True

            if v1_gateway:
                _LOGGER.debug(
                    "CAN BLE: V1/24955 gateway — opening explicit REMOTE_CONTROL seed/key after LocalHost identity src=0x%02X device=0x%02X",
                    self._gateway_can_address,
                    device_id,
                )

            # Cancel heartbeat for any previous session with a different device.
            # NOTE: deliberately no SESSION_CLOSE here — see the cover repeater.
            if self._rc_heartbeat_task and not self._rc_heartbeat_task.done():
                self._rc_heartbeat_task.cancel()
            self._rc_session_open = False
            self._rc_session_target = None
            self._rc_session_sid_bytes = bytes([self._RC_SESSION_ID_HI, self._RC_SESSION_ID_LO])

            _LOGGER.info(
                "CAN BLE: opening REMOTE_CONTROL session with device 0x%02X", device_id
            )
            self._rc_session_last_status_code = None
            sid_candidates = (bytes([self._RC_SESSION_ID_HI, self._RC_SESSION_ID_LO]),)

            # ── Step 1: request seed ────────────────────────────────
            loop = asyncio.get_running_loop()
            source_candidates: list[int] = []
            dynamic_time_source = None if v1_gateway else self._can_time_source
            raw_source_candidates = (
                (self._gateway_can_address,)
                if v1_gateway
                else (
                    self._gateway_can_address,
                    dynamic_time_source,
                    0xFA,
                    *sorted(self._can_device_types.keys()),
                    0x3A,
                    0x02,
                    0x12,
                )
            )
            for src in raw_source_candidates:
                if src is None:
                    continue
                if src not in source_candidates:
                    source_candidates.append(src)

            selected_source: int | None = None
            selected_target: int | None = None
            selected_sid_bytes: bytes | None = None
            seed: int | None = None

            target_candidates: list[int] = []
            raw_target_candidates = (device_id,) if v1_gateway else (device_id, self._can_time_source)
            for dst in raw_target_candidates:
                if dst is None:
                    continue
                if dst not in target_candidates:
                    target_candidates.append(dst)

            # Official IDS-CAN flow queries device sessions first
            # (device.Sessions.QueryDevice()) before trying to open one.
            # On some controllers this appears required before 0x42/0x43 are accepted.
            _LOGGER.debug(
                "CAN BLE: preflight call entering src=%s dst=%s",
                ",".join(f"0x{s:02X}" for s in source_candidates),
                ",".join(f"0x{d:02X}" for d in target_candidates),
            )
            await self._query_remote_control_sessions(
                client=client,
                source_candidates=source_candidates,
                target_candidates=target_candidates,
            )
            _LOGGER.debug("CAN BLE: preflight call completed")

            max_seed_rounds = 2 if v1_gateway else 1
            for seed_round in range(max_seed_rounds):
                if seed_round > 0:
                    _LOGGER.debug(
                        "CAN BLE: retrying explicit SESSION_REQUEST_SEED for V1 device 0x%02X (attempt %d/%d)",
                        device_id,
                        seed_round + 1,
                        max_seed_rounds,
                    )
                    await self._advertise_can_local_host_identity(
                        client, reason="pre-seed-retry", force=True
                    )
                    await asyncio.sleep(0.05)

                for dst in target_candidates:
                    for sid_bytes in sid_candidates:
                        for src in source_candidates:
                            seed = await self._request_session_seed(client, src, dst, sid_bytes)
                            if seed is not None:
                                selected_source = src
                                selected_target = dst
                                selected_sid_bytes = sid_bytes
                                break
                        if selected_source is not None:
                            break
                    if selected_source is not None:
                        break
                if selected_source is not None:
                    break

            if (
                selected_source is None
                or selected_target is None
                or selected_sid_bytes is None
                or seed is None
            ):
                if v1_gateway:
                    busy = self._rc_session_last_status_code == 0x0B
                    _LOGGER.warning(
                        "CAN BLE: explicit REMOTE_CONTROL seed %s on V1/24955 device 0x%02X after LocalHost identity (src=%s dst=%s); falling back to official auto-session wrapper",
                        "refused (device busy)" if busy else "timed out",
                        device_id,
                        ",".join(f"0x{s:02X}" for s in source_candidates),
                        ",".join(f"0x{d:02X}" for d in target_candidates),
                    )
                    self._rc_session_open = False
                    self._rc_session_target = device_id
                    return True
                else:
                    _LOGGER.warning(
                        "CAN BLE: REMOTE_CONTROL session seed timed out for device 0x%02X (tried src=%s dst=%s sid=0004)",
                        device_id,
                        ",".join(f"0x{s:02X}" for s in source_candidates),
                        ",".join(f"0x{d:02X}" for d in target_candidates),
                    )
                    return False

            if selected_source != self._gateway_can_address:
                _LOGGER.info(
                    "CAN BLE: session source accepted as 0x%02X (was 0x%02X)",
                    selected_source,
                    self._gateway_can_address,
                )
                self._gateway_can_address = selected_source

            # ── Step 2: encrypt seed, transmit key ────────────────
            # A key built from a stale seed is rejected with KEY_NOT_CORRECT;
            # recover once with a fresh seed instead of carrying on without a
            # session (the device then ignores the COMMAND).
            for key_attempt in range(2):
                if key_attempt:
                    await asyncio.sleep(_RC_SESSION_RESEED_SETTLE_S)
                    seed = await self._request_session_seed(
                        client, selected_source, selected_target, selected_sid_bytes
                    )
                    if seed is None:
                        _LOGGER.warning(
                            "CAN BLE: REMOTE_CONTROL re-seed failed for device 0x%02X",
                            device_id,
                        )
                        return False
                key = tea_encrypt(RC_CYPHER, seed)
                key_req = compose_ids_can_extended_wire_frame(
                    message_type=0x80,
                    source_address=selected_source,
                    target_address=selected_target,
                    message_data=0x43,  # SESSION_TRANSMIT_KEY
                    payload=self._rc_session_sid_bytes + key.to_bytes(4, "big"),
                )
                self._rc_session_last_status_code = None
                self._rc_session_key_future = loop.create_future()
                self._rc_session_expected_src = selected_target
                try:
                    _LOGGER.debug(
                        "CAN BLE: SESSION_TRANSMIT_KEY tx src=0x%02X dst=0x%02X frame=%s",
                        selected_source,
                        device_id,
                        key_req.hex(),
                    )
                    await self._write_can_frame(client, key_req, label="SESSION_TRANSMIT_KEY")
                    await asyncio.wait_for(
                        asyncio.shield(self._rc_session_key_future), timeout=3.0
                    )
                    break
                except asyncio.TimeoutError:
                    _LOGGER.warning("CAN BLE: REMOTE_CONTROL session key timed out for device 0x%02X", device_id)
                    return False
                except Exception as exc:
                    status = self._rc_session_last_status_code
                    if status == 0x0D and key_attempt == 0:
                        _LOGGER.warning(
                            "CAN BLE: REMOTE_CONTROL key rejected (KEY_NOT_CORRECT) for device 0x%02X; requesting a fresh seed",
                            device_id,
                        )
                        continue
                    if status is not None:
                        _LOGGER.warning(
                            "CAN BLE: REMOTE_CONTROL session key rejected for device 0x%02X status=0x%02X(%s)",
                            device_id,
                            status,
                            ids_can_response_name(status),
                        )
                    else:
                        _LOGGER.warning("CAN BLE: REMOTE_CONTROL session key error: %s", exc)
                    return False
                finally:
                    self._rc_session_key_future = None
                    self._rc_session_expected_src = None

            self._rc_session_open = True
            self._rc_session_target = device_id
            self._rc_session_dirty[device_id] = time.monotonic()
            self._start_rc_session_janitor()
            _LOGGER.info(
                "CAN BLE: REMOTE_CONTROL session established for device 0x%02X", device_id
            )
            # Start heartbeat task to keep session alive.
            self._rc_heartbeat_task = self.hass.async_create_background_task(
                self._rc_session_heartbeat(client, device_id),
                name=f"ha_onecontrol_rc_heartbeat_{device_id:02x}",
            )
            return True

    async def _query_remote_control_sessions(
        self,
        client: BleakClient,
        source_candidates: list[int],
        target_candidates: list[int],
    ) -> None:
        """Query session list/status before requesting seed for REMOTE_CONTROL.

        Decompiled official flow (IdsCanSessionManager.ActivateSessionAsync) calls
        `device.Sessions.QueryDevice()` whenever no session object is present.
                Official request payloads are not empty:
                    0x40 = SESSION_READ_LIST   payload=[index_hi, index_lo]
                    0x41 = SESSION_READ_STATUS payload=[session_hi, session_lo]
        """
        _LOGGER.debug(
            "CAN BLE: session preflight begin src=%s dst=%s",
            ",".join(f"0x{s:02X}" for s in source_candidates),
            ",".join(f"0x{d:02X}" for d in target_candidates),
        )
        try:
            sent = 0
            for dst in target_candidates:
                # Keep traffic small: probe with the first two most likely sources.
                for src in source_candidates[:2]:
                    preflight_requests = (
                        (0x40, "SESSION_READ_LIST", b"\x00\x00"),
                        # The first read-list response can report up to two supported
                        # sessions; index 1 mirrors the official paged query if more
                        # than two are present.
                        (0x40, "SESSION_READ_LIST", b"\x00\x01"),
                        (0x41, "SESSION_READ_STATUS", bytes([self._RC_SESSION_ID_HI, self._RC_SESSION_ID_LO])),
                    )
                    for req_code, label, payload in preflight_requests:
                        frame = compose_ids_can_extended_wire_frame(
                            message_type=0x80,
                            source_address=src,
                            target_address=dst,
                            message_data=req_code,
                            payload=payload,
                        )
                        _LOGGER.debug(
                            "CAN BLE: %s preflight tx src=0x%02X dst=0x%02X payload=%s frame=%s",
                            label,
                            src,
                            dst,
                            payload.hex(),
                            frame.hex(),
                        )
                        await self._write_can_frame(client, frame, label=label)
                        sent += 1
                        await asyncio.sleep(0.05)
            if sent:
                # Allow quick processing window before seed request loop.
                await asyncio.sleep(0.20)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("CAN BLE: session preflight query failed: %s", exc)

    def _note_rc_session_command(self, device_id: int) -> None:
        """Record that a COMMAND frame was just written for *device_id*.

        The janitor releases a session once it has been quiet for
        ``RC_SESSION_IDLE_RELEASE_S``, so every COMMAND counts as activity: a
        cover mid-travel and a burst of relay changes both keep their session.
        """
        if self._rc_session_target == device_id:
            self._rc_session_dirty[device_id] = time.monotonic()
            # A fresh COMMAND is unconfirmed until its own feedback arrives.
            self._rc_session_confirmed.discard(device_id)

    def _claim_rc_session(self, device_id: int) -> None:
        """Note that a COMMAND for *device_id* is about to be sent.

        Taken BEFORE the session handshake, because the handshake holds
        ``_rc_session_lock`` and a janitor waiting on that lock has already
        decided to reap.  The claim is counted, not flagged: a second command to
        the same device can start inside the first one's verify window, and the
        first one finishing must not release the claim the second still holds.
        """
        self._rc_session_awaiting_confirmation[device_id] = (
            self._rc_session_awaiting_confirmation.get(device_id, 0) + 1
        )

    def _release_rc_session_claim(self, device_id: int) -> None:
        """Drop one claim on *device_id*; the last one clears the entry."""
        count = self._rc_session_awaiting_confirmation.get(device_id, 0)
        if count <= 1:
            self._rc_session_awaiting_confirmation.pop(device_id, None)
        else:
            self._rc_session_awaiting_confirmation[device_id] = count - 1

    def _mark_rc_session_confirmed(self, device_id: int) -> None:
        """Note that DEVICE_STATUS confirmed the COMMAND for *device_id*.

        The session exists to get one COMMAND accepted.  Once the device reports
        the requested state there is nothing left to hold it for, and holding it
        keeps the coach's physical panel locked out of that device.
        """
        if self._rc_session_target == device_id:
            self._rc_session_confirmed.add(device_id)

    def _start_rc_session_janitor(self) -> None:
        """Start the idle-session janitor if it is not already running."""
        if self._rc_janitor_task is not None and not self._rc_janitor_task.done():
            return
        self._rc_janitor_task = self.hass.async_create_background_task(
            self._rc_session_janitor(), name="ha_onecontrol_rc_session_janitor"
        )

    def _stop_rc_session_janitor(self) -> None:
        """Cancel the idle-session janitor (the owed-session map is kept)."""
        if self._rc_janitor_task is not None and not self._rc_janitor_task.done():
            self._rc_janitor_task.cancel()
        self._rc_janitor_task = None

    async def _rc_session_janitor(self) -> None:
        """Release REMOTE_CONTROL sessions that nothing is using any more.

        A session belongs to whoever opened it until it is explicitly closed,
        and the device keeps it even after the BLE link drops.  Opening a
        session for a relay command and never closing it therefore leaves the
        coach's physical panel locked out of that device until the gateway is
        power-cycled — which is the whole point of reaping them here.

        The release lives here, not on the command path, on purpose: closing
        immediately after a relay write is what broke relays before (session
        terminations with reason 0x0E, COMMANDs unconfirmed, state reverting),
        so the close has to happen well after the write, from outside it.
        """
        try:
            while self._connected:
                await asyncio.sleep(RC_SESSION_JANITOR_INTERVAL_S)
                try:
                    await self._async_reap_idle_rc_sessions()
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug("CAN BLE: session janitor tick failed: %s", exc)
        except asyncio.CancelledError:
            pass

    async def _async_reap_idle_rc_sessions(self) -> None:
        """Close sessions that are idle and not owned by a cover movement.

        The skip conditions are checked twice: once before taking the lock, so
        an obviously busy device costs nothing, and again while holding it.  The
        second check is the one that matters — the seed/key handshake holds this
        lock for about a second on V1 gateways, so a command can start, claim the
        device and write its COMMAND while the janitor is queued behind that
        handshake.  Deciding before the lock and closing after it would put the
        close right behind that write.
        """
        if not self._rc_session_dirty:
            return
        for device_id in list(self._rc_session_dirty):
            if not self._rc_session_reapable(device_id):
                continue
            async with self._rc_session_lock:
                if not self._rc_session_reapable(device_id):
                    continue
                await self._async_close_rc_session_locked(
                    device_id, "idle since last command"
                )

    def _rc_session_reapable(self, device_id: int) -> bool:
        """Return True if *device_id*'s session may be released right now."""
        # A cover movement holds the session for its whole travel window.
        if self._cover_movement_active(device_id):
            return False
        # A COMMAND still waiting for its feedback (or its retry) holds it too:
        # the unconfirmed grace is shorter than the V1 verify window.
        if self._rc_session_awaiting_confirmation.get(device_id, 0):
            return False
        last_command = self._rc_session_dirty.get(device_id)
        if last_command is None:
            return False
        grace = (
            RC_SESSION_CONFIRMED_RELEASE_S
            if device_id in self._rc_session_confirmed
            else RC_SESSION_IDLE_RELEASE_S
        )
        return time.monotonic() - last_command >= grace

    def _cover_movement_active(self, device_id: int) -> bool:
        """Return True if a running cover movement owns *device_id*.

        ``_cover_command_tasks`` is keyed by the ``"tt:dd"`` cover key the
        ``covers`` map uses, so the device id cannot be used as a bare dict
        key here — match on the device half of the key instead.
        """
        suffix = f":{device_id:02x}"
        return any(key.endswith(suffix) for key in self._cover_command_tasks)

    async def _async_release_all_rc_sessions(self, reason: str) -> None:
        """Close every session this coordinator still owes, best effort.

        Bounded: this runs during teardown, where a hung write must not keep the
        entry from unloading.
        """
        try:
            # ONE bound for the whole sweep: teardown must not be held up by a
            # multiple of this value when several sessions are owed.  Anything
            # still owed keeps its debt and is retried by the janitor.
            async with asyncio.timeout(RC_SESSION_RELEASE_TIMEOUT_S):
                for device_id in list(self._rc_session_dirty):
                    await self._async_close_remote_control_session(device_id, reason)
        except TimeoutError:
            _LOGGER.warning(
                "CAN BLE: session release did not finish within %.1fs (%s)",
                RC_SESSION_RELEASE_TIMEOUT_S,
                reason,
            )

    async def _async_close_remote_control_session(
        self, device_id: int | None = None, reason: str = ""
    ) -> None:
        """Release a REMOTE_CONTROL session so local controls regain the device.

        A session stays owned by whoever opened it until it is explicitly
        closed — dropping the heartbeat is not enough.  A device left owned
        refuses commands from the RV's physical control panel, which is how a
        finished awning command used to lock the panel out of every
        slide/awning until the gateway was power-cycled.

        Mirrors the official client's CloseSession: REQUEST 0x45 carrying the
        two session-id bytes.

        Called when a cover movement ends, and by the janitor once a session has
        gone quiet — never from the relay command path.  Closing right after a
        relay write was tried in 1.0.48 and reverted: the device began
        terminating sessions with reason 0x0E and relay COMMANDs stopped being
        confirmed, so lights reverted a few seconds after each change.
        """
        async with self._rc_session_lock:
            await self._async_close_rc_session_locked(device_id, reason)

    async def _async_close_rc_session_locked(
        self, device_id: int | None = None, reason: str = ""
    ) -> None:
        """Release the session.  Caller already holds ``_rc_session_lock``."""
        target = device_id if device_id is not None else self._rc_session_target
        if target is None:
            return
        self._rc_session_awaiting_confirmation.pop(target, None)

        client = self._client
        sid_bytes = self._rc_session_sid_bytes

        # Only tear down the in-memory session state when this is the session we
        # currently hold.  Releasing a device that a *previous* command left
        # behind must not cancel the heartbeat of the live one.
        if target == self._rc_session_target:
            if self._rc_heartbeat_task and not self._rc_heartbeat_task.done():
                self._rc_heartbeat_task.cancel()
            self._rc_heartbeat_task = None
            self._rc_session_open = False
            self._rc_session_target = None

        if not (client and self._connected and self._can_read_subscribed):
            # Link already gone — the frame cannot go out now, but the device
            # still counts the session as open (it survives a link drop), so the
            # debt is kept and retried by the janitor after the reconnect.
            return

        frame = compose_ids_can_extended_wire_frame(
            message_type=0x80,
            source_address=self._gateway_can_address,
            target_address=target,
            message_data=0x45,  # SESSION_CLOSE
            payload=sid_bytes,
        )
        try:
            await self._write_can_frame(client, frame, label="SESSION_CLOSE")
            _LOGGER.info(
                "CAN BLE: released REMOTE_CONTROL session on device 0x%02X (%s)",
                target,
                reason or "done",
            )
        except Exception as exc:  # noqa: BLE001
            # Keep the debt and re-stamp it: the next janitor pass retries after
            # another full grace period instead of spinning on a failing write.
            self._rc_session_dirty[target] = time.monotonic()
            _LOGGER.warning(
                "CAN BLE: failed to release REMOTE_CONTROL session on device 0x%02X: %s",
                target,
                exc,
            )
            return
        self._rc_session_dirty.pop(target, None)
        self._rc_session_confirmed.discard(target)

    async def _rc_session_heartbeat(self, client: BleakClient, device_id: int) -> None:
        """Send SESSION_HEARTBEAT (0x44) to keep the REMOTE_CONTROL session alive.

        The X180T motor controller terminates the session with RESPONSE.TIMEOUT
        (0x0F) after ~1s of inactivity, so heartbeat every
        ``_RC_SESSION_HEARTBEAT_S`` (0.5s) to keep the momentary H-bridge
        energized while the awning/slide runs.
        """
        try:
            while self._rc_session_open and self._rc_session_target == device_id and self._connected:
                await asyncio.sleep(_RC_SESSION_HEARTBEAT_S)
                if not (self._rc_session_open and self._rc_session_target == device_id and self._connected):
                    break
                hb_frame = compose_ids_can_extended_wire_frame(
                    message_type=0x80,
                    source_address=self._gateway_can_address,
                    target_address=device_id,
                    message_data=0x44,  # SESSION_HEARTBEAT
                    payload=self._rc_session_sid_bytes,
                )
                try:
                    await self._write_can_frame(client, hb_frame, label="SESSION_HEARTBEAT")
                    _LOGGER.debug(
                        "CAN BLE: REMOTE_CONTROL heartbeat → device 0x%02X", device_id
                    )
                except Exception as exc:
                    _LOGGER.warning("CAN BLE: REMOTE_CONTROL heartbeat failed: %s", exc)
                    break
        except asyncio.CancelledError:
            pass
        finally:
            if self._rc_session_target == device_id:
                self._rc_session_open = False
                self._rc_session_target = None

    # ------------------------------------------------------------------
    # Step 1: UNLOCK_STATUS challenge → KEY response
    # ------------------------------------------------------------------

    async def _async_bond_with_pin(self, client: BleakClient) -> bool:
        """Bond with the gateway so the link is encrypted, using the PIN agent.

        Called when a characteristic read is refused with ATT error 5.  The PIN
        agent registered before connecting answers BlueZ's passkey request.
        """
        if not hasattr(client, "pair"):
            _LOGGER.warning("Cannot bond: pair() unavailable on this client")
            return False
        try:
            paired = await client.pair()
        except Exception as exc:  # noqa: BLE001
            if await async_is_locally_bonded(self.address, self._connect_adapter):
                _LOGGER.info(
                    "pair() raised (%s) but BlueZ reports a bond — continuing", exc
                )
            else:
                _LOGGER.warning("PIN bonding failed: %s", exc)
                return False
        else:
            if not paired and not await async_is_locally_bonded(
                self.address, self._connect_adapter
            ):
                _LOGGER.warning("PIN bonding returned False and BlueZ reports no bond")
                return False

        self._pin_dbus_succeeded = True
        # Let the bond settle before re-reading; the gateway rejects reads that
        # race the encryption change.
        await asyncio.sleep(1.0)
        _LOGGER.info("PIN bond established for %s", self.address)
        return True

    async def _authenticate_step1(self, client: BleakClient) -> None:
        """Read UNLOCK_STATUS, compute 4-byte TEA key, write to KEY."""
        _LOGGER.debug("Step 1: reading UNLOCK_STATUS")
        try:
            data = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
        except BleakError as exc:
            if self._proxy_pair_skipped and _is_insufficient_auth(exc):
                # pair() was skipped because the proxy holds the bond, but the
                # link is not encrypted.  Ask the proxy to pair once: with a
                # stored key that only encrypts; without one it pairs anew,
                # which the gateway accepts only while Connect is pressed.
                self._proxy_pair_skipped = False
                _LOGGER.info(
                    "Step 1: UNLOCK_STATUS requires an encrypted link — "
                    "asking proxy %s to pair and retrying",
                    self.connection_source,
                )
                try:
                    paired = await self._pair(client)
                except Exception as pair_exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "Step 1: pair() through proxy %s failed: %s",
                        self.connection_source, pair_exc,
                    )
                    if isinstance(pair_exc, _PairingHang):
                        # Stuck mid-pairing: end the attempt now.
                        raise
                    return
                _LOGGER.info("Step 1: pair() through proxy result: %s", paired)
                try:
                    data = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
                except BleakError as retry_exc:
                    _LOGGER.warning(
                        "Step 1: UNLOCK_STATUS still unreadable after pairing: %s",
                        retry_exc,
                    )
                    return
            elif self.is_pin_gateway and _is_insufficient_auth(exc):
                # This gateway wants an encrypted link before handing over the
                # challenge.  Bond with the PIN and read it again.
                _LOGGER.info(
                    "Step 1: UNLOCK_STATUS requires an encrypted link — "
                    "bonding with the gateway PIN and retrying"
                )
                if not await self._async_bond_with_pin(client):
                    return
                try:
                    data = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
                except BleakError as retry_exc:
                    _LOGGER.warning(
                        "Step 1: UNLOCK_STATUS still unreadable after bonding: %s",
                        retry_exc,
                    )
                    return
            else:
                _LOGGER.warning("Step 1: failed to read UNLOCK_STATUS: %s", exc)
                return

        text = data.decode("utf-8", errors="replace")
        if "unlocked" in text.lower():
            _LOGGER.info("Step 1: gateway already unlocked")
            self._authenticated = True
            self._last_event_time = time.monotonic()
            self.async_set_updated_data(self._build_data())
            return

        if len(data) != 4:
            _LOGGER.warning("Step 1: unexpected UNLOCK_STATUS size %d", len(data))
            return

        if data == b"\x00\x00\x00\x00":
            _LOGGER.warning("Step 1: all-zeros challenge — gateway not ready")
            return

        _LOGGER.debug("Step 1: challenge = %s", data.hex())
        key = calculate_step1_key(data)
        _LOGGER.debug("Step 1: writing key = %s", key.hex())

        await client.write_gatt_char(KEY_CHAR_UUID, key, response=False)

        await asyncio.sleep(UNLOCK_VERIFY_DELAY)
        verify = await client.read_gatt_char(UNLOCK_STATUS_CHAR_UUID)
        verify_text = verify.decode("utf-8", errors="replace")
        if "unlocked" in verify_text.lower():
            _LOGGER.info("Step 1: gateway UNLOCKED")
            self._authenticated = True
            self._last_event_time = time.monotonic()
            self.async_set_updated_data(self._build_data())
        else:
            _LOGGER.warning("Step 1: unlock verify failed — got %s", verify.hex())

    # ------------------------------------------------------------------
    # Enable notifications
    # ------------------------------------------------------------------

    async def _enable_notifications(self, client: BleakClient) -> None:
        """Subscribe to DATA_READ and SEED characteristics.

        Without DATA_READ nothing ever arrives (no GatewayInformation, so no
        bootstrap and no heartbeat), and PIN gateways cannot authenticate
        without SEED.  Those failures fail the connect attempt so it is
        retried, rather than leaving a connected link that never recovers.
        """
        try:
            await client.start_notify(DATA_READ_CHAR_UUID, self._on_data_read)
            _LOGGER.warning("Subscribed to DATA_READ (0x0034)")
        except BleakError as exc:
            raise BleakError(f"Failed to subscribe DATA_READ: {exc}") from exc

        try:
            await client.start_notify(SEED_CHAR_UUID, self._on_seed_notification)
            _LOGGER.warning("Subscribed to SEED (0x0011)")
        except BleakError as exc:
            if self.is_pin_gateway:
                raise BleakError(f"Failed to subscribe SEED: {exc}") from exc
            _LOGGER.warning("Failed to subscribe SEED: %s", exc)

    async def _async_has_proven_bond(self) -> bool:
        """True when BlueZ holds a bond on the adapter that last authenticated.

        CONF_BONDED_SOURCE is only written after a successful authentication,
        so a bond on that adapter is one that has worked.  A bond that never
        authenticated (wrong pairing type, leftover from another setup) does not
        qualify and is still removed by the stale-bond handling.
        """
        stored: str | None = self.entry.options.get(CONF_BONDED_SOURCE)
        if not stored:
            return False
        bonded_macs = await async_get_bonded_adapter_macs(self.address)
        return _normalize_source(stored) in {
            _normalize_source(m) for m in bonded_macs
        }

    async def _remove_stale_bond(self) -> None:
        """Remove a stale bond and reset for re-pairing.

        Called when authentication fails repeatedly on a PIN gateway,
        suggesting the bond keys are out of sync.
        """
        if not self.is_pin_gateway:
            return

        if await self._async_has_proven_bond():
            _LOGGER.info(
                "Keeping bond for PIN gateway %s — it has authenticated before",
                self.address,
            )
            return

        _LOGGER.info("Removing stale bond for PIN gateway %s", self.address)
        removed = await remove_bond(self.address, self._connect_adapter)
        if removed:
            self._pin_already_bonded = False
            _LOGGER.info("Bond removed — will re-pair on next connection")
        else:
            _LOGGER.warning("Could not remove bond for %s", self.address)

    # ------------------------------------------------------------------
    # Step 2: SEED notification → 16-byte KEY response
    # ------------------------------------------------------------------

    def _on_seed_notification(
        self, characteristic: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle SEED notification — schedule Step 2 auth."""
        _LOGGER.debug("Step 2: SEED notification = %s", bytes(data).hex())
        self.hass.async_create_task(self._authenticate_step2(bytes(data)))

    async def _authenticate_step2(self, seed: bytes) -> None:
        """Compute 16-byte auth key and write to KEY characteristic."""
        if len(seed) != 4:
            _LOGGER.warning("Step 2: unexpected seed size %d", len(seed))
            return

        key = calculate_step2_key(seed, self.gateway_pin)
        _LOGGER.debug("Step 2: writing auth key = %s", key.hex())

        if self._client is None:
            _LOGGER.warning("Step 2: no BLE client")
            return

        try:
            await self._client.write_gatt_char(KEY_CHAR_UUID, key, response=False)
            _LOGGER.info("Step 2: auth key written — authentication complete")
            self._authenticated = True
            self._last_event_time = time.monotonic()
            self.async_set_updated_data(self._build_data())
        except BleakError as exc:
            _LOGGER.error("Step 2: failed to write KEY: %s", exc)

    # ------------------------------------------------------------------
    # Metadata request (triggered 500ms after GatewayInfo)
    # ------------------------------------------------------------------

    async def _send_metadata_request(self, table_id: int) -> None:
        """Send GetDevicesMetadata for a single table ID."""
        cmd = self._cmd.build_get_devices_metadata(table_id)
        cmd_id = int.from_bytes(cmd[0:2], "little")
        self._pending_metadata_cmdids[cmd_id] = table_id
        self._pending_metadata_entries.pop(cmd_id, None)
        self._metadata_requested_tables.add(table_id)
        try:
            await self.async_send_command(cmd)
            _LOGGER.info("Sent GetDevicesMetadata for table %d (cmdId=%d)", table_id, cmd_id)
        except Exception as exc:
            self._pending_metadata_cmdids.pop(cmd_id, None)
            self._pending_metadata_entries.pop(cmd_id, None)
            _LOGGER.warning("Failed to send metadata request: %s", exc)

    async def _retry_metadata_after_rejection(self, table_id: int) -> None:
        """Retry GetDevicesMetadata 10s after a rejection.

        At most one retry task is queued per table at any time; callers must
        check _metadata_retry_pending before scheduling.
        """
        try:
            await asyncio.sleep(10.0)
            if not self._connected:
                return
            if self._is_startup_bootstrap_active(table_id):
                _LOGGER.debug(
                    "Retry for metadata table %d suppressed — startup bootstrap active",
                    table_id,
                )
                return
            if table_id in self._metadata_loaded_tables:
                return
            _LOGGER.debug("Retrying metadata for table_id=%d after 0x0f rejection", table_id)
            self._metadata_requested_tables.discard(table_id)
            if table_id not in self._get_devices_loaded_tables:
                self._cmd_correlation_stats["metadata_waiting_get_devices"] += 1
                _LOGGER.debug(
                    "Retry for metadata table %d deferred — waiting for GetDevices completion",
                    table_id,
                )
                return
            await self._send_metadata_request(table_id)
        finally:
            self._metadata_retry_pending.discard(table_id)

    async def _send_initial_get_devices(self) -> None:
        """Send GetDevices at T+500ms to wake the gateway before metadata is requested.

        Mirrors v2.7.2 Android plugin sequencing: GetDevices fires 500ms after
        notifications are enabled, metadata fires 1500ms after.  Some gateway
        firmware requires the device-list request to be processed before it will
        serve GetDevicesMetadata.

        If GatewayInfo hasn't arrived within 500ms this call is a no-op; the
        GatewayInfo handler will call _do_send_initial_get_devices() directly
        as a fallback when it stores the first GatewayInfo event.
        """
        await asyncio.sleep(0.5)
        if self.gateway_info is not None:
            self._ensure_startup_bootstrap(self.gateway_info.table_id)

    async def _do_send_initial_get_devices(self) -> None:
        """Send the initial GetDevices command if not already sent.

        Idempotent — skipped if already sent or if connection/auth state is invalid.
        """
        if self._initial_get_devices_sent:
            return
        if not self._connected or not self._authenticated:
            return
        if self.gateway_info is None:
            return
        try:
            cmd_id = await self._send_get_devices_request(self.gateway_info.table_id)
            self._initial_get_devices_sent = True
            _LOGGER.debug(
                "Initial GetDevices sent for table %d (cmdId=%d)",
                self.gateway_info.table_id, cmd_id,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Initial GetDevices failed: %s", exc)

    async def _request_metadata_after_delay(self, table_id: int) -> None:
        """Wait 1500ms then request metadata.

        The 1.5 s delay matches the v2.7.2 Android plugin (GetDevices at T+500ms,
        metadata at T+1500ms), giving the gateway time to process the device-list
        request before we ask for metadata.
        """
        await asyncio.sleep(1.5)
        if self._is_startup_bootstrap_active(table_id):
            _LOGGER.debug(
                "Metadata request for table %d suppressed — startup bootstrap active",
                table_id,
            )
            return
        if table_id in self._metadata_loaded_tables:
            return
        if table_id in self._metadata_requested_tables:
            return
        if table_id not in self._get_devices_loaded_tables:
            self._cmd_correlation_stats["metadata_waiting_get_devices"] += 1
            _LOGGER.debug(
                "Metadata request deferred for table %d — waiting for GetDevices completion",
                table_id,
            )
            return
        await self._send_metadata_request(table_id)

    def _ensure_metadata_for_table(self, table_id: int) -> None:
        """Request metadata for an observed table_id if not yet requested/loaded/rejected.

        Implements the observed-table path: any status event carrying a table_id
        triggers a metadata request for that table if we haven't already loaded or
        requested it.
        """
        if table_id == 0:
            return
        if (
            table_id in self._metadata_loaded_tables
            or table_id in self._metadata_requested_tables
        ):
            return
        if self._is_startup_bootstrap_active(table_id):
            _LOGGER.debug(
                "Observed table_id=%d while startup bootstrap is active — waiting",
                table_id,
            )
            return
        if table_id not in self._get_devices_loaded_tables:
            self._cmd_correlation_stats["metadata_waiting_get_devices"] += 1
            _LOGGER.debug(
                "Observed table_id=%d but delaying metadata until GetDevices completes",
                table_id,
            )
            return
        _LOGGER.debug("Requesting metadata for observed table_id=%d", table_id)
        self.hass.async_create_task(self._send_metadata_request(table_id))

    # ------------------------------------------------------------------
    # Heartbeat keepalive (GetDevices every 5 seconds)
    # ------------------------------------------------------------------

    def _start_heartbeat(self) -> None:
        """Start the heartbeat loop after authentication."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            return
        self._stop_heartbeat()
        self._heartbeat_task = self.hass.async_create_background_task(
            self._heartbeat_loop(), name="ha_onecontrol_heartbeat"
        )
        _LOGGER.debug("Heartbeat started (every %.0fs)", HEARTBEAT_INTERVAL)

    def _stop_heartbeat(self) -> None:
        """Cancel the heartbeat loop."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
            _LOGGER.debug("Heartbeat stopped")

    async def _heartbeat_loop(self) -> None:
        """Send GetDevices periodically to keep BLE connection alive.

        Also monitors data freshness — if no events for STALE_CONNECTION_TIMEOUT
        seconds, forces a reconnect.

        On the MyRvLink path this loop is the only stale check, so every
        abnormal exit drops the link and makes sure a reconnect is scheduled.
        Exiting while the link still looked connected left the coordinator
        "connected" with no heartbeat, and it never recovered (issue #16).

        Reference: Android HEARTBEAT_INTERVAL_MS = 5000L
        """
        client = self._client
        was_healthy = True
        try:
            while self._connected and self._authenticated:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                if not self._connected or not self.gateway_info:
                    break

                # Entities only re-evaluate availability when they write state,
                # and a silent gateway triggers no writes.  Push one update when
                # data goes stale so all entities go unavailable together.
                healthy = self.data_healthy
                if was_healthy and not healthy:
                    self.async_update_listeners()
                was_healthy = healthy

                # Stale connection detection
                if (
                    self._last_event_time > 0
                    and (time.monotonic() - self._last_event_time) > STALE_CONNECTION_TIMEOUT
                ):
                    _LOGGER.warning(
                        "No events for %.0fs — connection stale, forcing reconnect",
                        STALE_CONNECTION_TIMEOUT,
                    )
                    await self._drop_stalled_link(client)
                    break

                try:
                    if self._is_startup_bootstrap_active(self.gateway_info.table_id):
                        continue
                    await self._send_get_devices_request(self.gateway_info.table_id)
                except BleakError as exc:
                    _LOGGER.warning("Heartbeat BLE write failed: %s — forcing reconnect", exc)
                    await self._drop_stalled_link(client)
                    break
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Heartbeat error — forcing reconnect")
                    await self._drop_stalled_link(client)
                    break
        except asyncio.CancelledError:
            pass
        _LOGGER.debug("Heartbeat loop exited")

    async def _drop_stalled_link(self, client: BleakClient | None) -> None:
        """Disconnect a link the heartbeat gave up on, and make sure it reconnects.

        disconnect() normally fires _on_disconnect, which schedules the
        reconnect.  When it raises, hangs, or the callback never comes, trigger
        _on_disconnect ourselves — same recovery as the CAN BLE keepalive.
        """
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), _STALLED_DISCONNECT_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                pass
        if self._connected and self._client is client:
            self._on_disconnect(client)

    # ------------------------------------------------------------------
    # DATA_READ notification handler (COBS stream)
    # ------------------------------------------------------------------

    def _on_data_read(
        self, characteristic: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Receive raw bytes from DATA_READ, feed through COBS decoder."""
        # A closed coordinator must not dispatch: its entities and platforms
        # are being torn down (see async_unload_entry).
        if self._closed:
            return
        for byte_val in data:
            frame = self._decoder.decode_byte(byte_val)
            if frame is not None:
                _LOGGER.debug("DATA_READ frame received: %s", frame.hex())
                self._process_frame(frame)

    def _process_frame(self, frame: bytes) -> None:
        """Parse a decoded COBS frame and update coordinator state."""
        if not frame:
            return

        # Track data freshness
        self._last_event_time = time.monotonic()
        self._last_frame_time = self._last_event_time

        event_type = frame[0]

        # Detect metadata error/completion responses before full parse.
        # responseType byte 3: 0x01=SuccessMulti, 0x81=SuccessComplete, 0x02/0x82=Fail
        # Reference: METADATA_RETRIEVAL.md § Response Format; MyRvLinkCommandGetDevicesMetadata.cs
        if event_type == 0x02 and len(frame) >= 4:
            response_type = frame[3] & 0xFF
            if response_type == 0x81:
                # SuccessComplete: final frame carrying DeviceMetadataTableCrc (bytes 4–7 LE)
                # and total device count (byte 8). Validate CRC against GatewayInformation.
                cmd_id = (frame[1] & 0xFF) | ((frame[2] & 0xFF) << 8)
                completed_get_devices_table = self._pending_get_devices_cmdids.pop(cmd_id, None)
                if completed_get_devices_table is not None:
                    self._cmd_correlation_stats["get_devices_completed"] += 1
                    self._get_devices_loaded_tables.add(completed_get_devices_table)
                    self._resolve_bootstrap_waiter(
                        "get_devices", completed_get_devices_table, "completed"
                    )
                    _LOGGER.debug(
                        "GetDevices completion frame (cmdId=%d table=%d, loaded_tables=%d)",
                        cmd_id,
                        completed_get_devices_table,
                        len(self._get_devices_loaded_tables),
                    )
                    if (
                        completed_get_devices_table not in self._metadata_loaded_tables
                        and completed_get_devices_table not in self._metadata_requested_tables
                        and not self._is_startup_bootstrap_active(completed_get_devices_table)
                    ):
                        _LOGGER.debug(
                            "Scheduling metadata request after GetDevices completion for table %d",
                            completed_get_devices_table,
                        )
                        self.hass.async_create_task(
                            self._send_metadata_request(completed_get_devices_table)
                        )
                    return
                completed_table = self._pending_metadata_cmdids.pop(cmd_id, None)
                if completed_table is not None and len(frame) >= 8:
                    # CRC is big-endian per MyRvLinkCommandGetDevicesMetadataResponseCompleted.cs
                    # (GetValueUInt32 defaults to Endian.Big in ArrayExtension.cs)
                    response_crc = int.from_bytes(frame[4:8], "big")
                    response_count = frame[8] & 0xFF if len(frame) >= 9 else None
                    staged_entries = self._pending_metadata_entries.pop(cmd_id, {})
                    staged_count = len(staged_entries)
                    expected_crc = (
                        self.gateway_info.device_metadata_table_crc
                        if self.gateway_info is not None
                        else 0
                    )
                    if expected_crc != 0 and response_crc != expected_crc:
                        self._cmd_correlation_stats["metadata_commit_crc_mismatch"] += 1
                        _LOGGER.warning(
                            "Metadata CRC mismatch for table %d: "
                            "response=0x%08x, expected=0x%08x — discarding",
                            completed_table,
                            response_crc,
                            expected_crc,
                        )
                        self._metadata_loaded_tables.discard(completed_table)
                        self._metadata_requested_tables.discard(completed_table)
                        self._last_metadata_crc = None
                    elif response_count is not None and response_count != staged_count:
                        self._cmd_correlation_stats["metadata_commit_count_mismatch"] += 1
                        _LOGGER.warning(
                            "Metadata count mismatch for table %d: completed=%d staged=%d — discarding",
                            completed_table,
                            response_count,
                            staged_count,
                        )
                        self._metadata_loaded_tables.discard(completed_table)
                        self._metadata_requested_tables.discard(completed_table)
                        self._last_metadata_crc = None
                    else:
                        for meta in staged_entries.values():
                            self._process_metadata(meta)
                        self._metadata_loaded_tables.add(completed_table)
                        self._last_metadata_crc = response_crc
                        self._cmd_correlation_stats["metadata_commit_success"] += 1
                        self._commit_identity_table(completed_table)
                        self._resolve_bootstrap_waiter("metadata", completed_table, "completed")
                        _LOGGER.debug(
                            "Metadata completion OK for table %d (CRC=0x%08x, entries=%d)",
                            completed_table,
                            response_crc,
                            staged_count,
                        )
                        self.hass.async_create_task(
                            self._async_seed_silent_devices(completed_table)
                        )
                        self.hass.async_create_task(
                            self._async_seed_silent_tanks(completed_table)
                        )
                return
            if response_type == 0x82:
                cmd_id = (frame[1] & 0xFF) | ((frame[2] & 0xFF) << 8)
                rejected_table = self._pending_metadata_cmdids.pop(cmd_id, None)
                self._pending_metadata_entries.pop(cmd_id, None)
                if rejected_table is not None:
                    error_code = frame[4] & 0xFF if len(frame) >= 5 else -1
                    rejection_result = (
                        f"rejected:0x{error_code:02x}" if error_code >= 0 else "rejected"
                    )
                    if error_code == 0x0F:
                        retry_count = self._metadata_retry_counts.get(rejected_table, 0) + 1
                        self._metadata_retry_counts[rejected_table] = retry_count
                        self._resolve_bootstrap_waiter("metadata", rejected_table, rejection_result)
                        if rejected_table not in self._metadata_retry_pending:
                            self._metadata_retry_pending.add(rejected_table)
                            self._cmd_correlation_stats["metadata_retry_scheduled"] += 1
                            _LOGGER.warning(
                                "Metadata rejected by gateway for table_id=%d (errorCode=0x0f)"
                                " — scheduling retry #%d in 10s",
                                rejected_table,
                                retry_count,
                            )
                            self.hass.async_create_task(
                                self._retry_metadata_after_rejection(rejected_table)
                            )
                        else:
                            _LOGGER.debug(
                                "Metadata retry already pending for table_id=%d — skipping duplicate",
                                rejected_table,
                            )
                    else:
                        self._resolve_bootstrap_waiter("metadata", rejected_table, rejection_result)
                        _LOGGER.warning(
                            "Metadata request failed for table_id=%d (errorCode=0x%02x)",
                            rejected_table,
                            error_code if error_code >= 0 else 0,
                        )
                else:
                    # Check if this is a GetDevices rejection instead of metadata.
                    gd_table = self._pending_get_devices_cmdids.pop(cmd_id, None)
                    if gd_table is not None:
                        self._cmd_correlation_stats["get_devices_rejected"] += 1
                        self._get_devices_loaded_tables.discard(gd_table)
                        error_code = frame[4] & 0xFF if len(frame) >= 5 else -1
                        rejection_result = (
                            f"rejected:0x{error_code:02x}" if error_code >= 0 else "rejected"
                        )
                        reject_count = self._get_devices_reject_counts.get(gd_table, 0) + 1
                        self._get_devices_reject_counts[gd_table] = reject_count
                        self._resolve_bootstrap_waiter("get_devices", gd_table, rejection_result)
                        _LOGGER.warning(
                            "GetDevices rejected by gateway for table_id=%d "
                            "(cmdId=%d errorCode=0x%02x, reject #%d) — bootstrap will retry",
                            gd_table, cmd_id,
                            error_code if error_code >= 0 else 0,
                            reject_count,
                        )
                    else:
                        self._cmd_correlation_stats["command_error_unknown"] += 1
                        count = self._unknown_command_counts.get(cmd_id, 0) + 1
                        self._unknown_command_counts[cmd_id] = count
                        if count <= 3 or count in (10, 50, 100) or count % 500 == 0:
                            _LOGGER.debug(
                                "Command error response for unknown cmdId=%d (count=%d)",
                                cmd_id,
                                count,
                            )
                return
            # SuccessMulti (0x01): contains actual device/metadata entries.
            # GetDevices and GetDevicesMetadata both use event_type=0x02 with
            # response_type=0x01; the ONLY distinguisher is the cmdId in bytes 1-2.
            # Without this gate, GetDevices device-row frames (payloadSize=10) are
            # incorrectly passed to parse_metadata_response and silently skipped.
            if response_type == 0x01 and len(frame) >= 3:
                cmd_id = (frame[1] & 0xFF) | ((frame[2] & 0xFF) << 8)
                if cmd_id not in self._pending_metadata_cmdids:
                    if cmd_id in self._pending_get_devices_cmdids:
                        self._cmd_correlation_stats[
                            "metadata_success_multi_discarded_get_devices"
                        ] += 1
                        _LOGGER.debug(
                            "GetDevices response frame (cmdId=%d) — discarding "
                            "(not a metadata request)", cmd_id
                        )
                    else:
                        self._cmd_correlation_stats[
                            "metadata_success_multi_discarded_unknown"
                        ] += 1
                        count = self._unknown_command_counts.get(cmd_id, 0) + 1
                        self._unknown_command_counts[cmd_id] = count
                        if count <= 3 or count in (10, 50, 100) or count % 500 == 0:
                            _LOGGER.debug(
                                "Command response frame for unknown cmdId=%d — discarding (count=%d)",
                                cmd_id,
                                count,
                            )
                    return
                self._cmd_correlation_stats["metadata_success_multi_accepted"] += 1
                staged = self._pending_metadata_entries.setdefault(cmd_id, {})
                added = 0
                for meta in parse_metadata_response(frame):
                    key = _device_key(meta.table_id, meta.device_id)
                    if key not in staged:
                        added += 1
                    staged[key] = meta
                if added:
                    self._cmd_correlation_stats["metadata_entries_staged"] += added
                return

        event = parse_event(frame)
        _LOGGER.debug(
            "Event 0x%02X (%d bytes): %s",
            event_type,
            len(frame),
            type(event).__name__ if not isinstance(event, (bytes, bytearray, type(None))) else "raw",
        )

        # Log tank events explicitly at INFO so they appear in HA logs
        try:
            if isinstance(event, list):
                for item in event:
                    if isinstance(item, TankLevel):
                        _LOGGER.info(
                            "Received tank list event: table=%d device=0x%02x level=%d%%",
                            item.table_id,
                            item.device_id,
                            item.level,
                        )
            elif isinstance(event, TankLevel):
                _LOGGER.debug(
                    "Received single tank event: table=%d device=0x%02x level=%d%%",
                    event.table_id,
                    event.device_id,
                    event.level,
                )
        except Exception:
            _LOGGER.exception("Error logging tank event")

        # ── Update accumulated state ──────────────────────────────────
        if isinstance(event, GatewayInformation):
            _LOGGER.debug(
                "GatewayInfo: table_id=%d, devices=%d, "
                "table_crc=0x%08x, metadata_crc=0x%08x",
                event.table_id,
                event.device_count,
                event.device_table_crc,
                event.device_metadata_table_crc,
            )

            # CRC-gated metadata logic (mirrors official app DeviceMetadataTracker):
            # If the gateway reports the same DeviceMetadataTableCrc we last loaded,
            # the metadata in _metadata_raw is still valid — restore tracking state
            # and skip the BLE request entirely.
            # If the CRC has changed, invalidate cached metadata for this table so
            # a fresh request is triggered (e.g. after a gateway firmware update).
            crc = event.device_metadata_table_crc
            if crc != 0 and crc == self._last_metadata_crc:
                self._metadata_loaded_tables.add(event.table_id)
                _LOGGER.debug(
                    "Metadata CRC unchanged (0x%08x), skipping re-request for table %d",
                    crc,
                    event.table_id,
                )
            elif (
                self._last_metadata_crc is not None
                and crc != self._last_metadata_crc
                and event.table_id in self._metadata_loaded_tables
            ):
                _LOGGER.info(
                    "Metadata CRC changed (0x%08x → 0x%08x), invalidating table %d",
                    self._last_metadata_crc,
                    crc,
                    event.table_id,
                )
                self._last_metadata_crc = None
                prefix = f"{event.table_id:02x}:"
                for k in list(self._metadata_raw):
                    if k.startswith(prefix):
                        del self._metadata_raw[k]
                        self.device_names.pop(k, None)
                self._suspend_identity_table(event.table_id)
                self._metadata_requested_tables.discard(event.table_id)
                self._metadata_loaded_tables.discard(event.table_id)
                self._metadata_rejected_tables.discard(event.table_id)

            previous_table = self._current_table_id()
            self.gateway_info = event
            if event.table_id != previous_table and event.table_id in self._identity_tables:
                # Back on a table whose metadata we already hold.
                self._repoint_identities(event.table_id)

            self._ensure_startup_bootstrap(event.table_id)

        elif isinstance(event, RvStatus):
            self.rv_status = event
            _LOGGER.debug(
                "RvStatus: voltage=%s V, temp=%s °F",
                f"{event.voltage:.2f}" if event.voltage is not None else "N/A",
                f"{event.temperature:.1f}" if event.temperature is not None else "N/A",
            )

        elif isinstance(event, RelayStatus):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping RelayStatus with invalid device_id=0x%02x", event.device_id)
                return
            key = _device_key(event.table_id, event.device_id)
            self.relays[key] = event
            self._ensure_metadata_for_table(event.table_id)
            # Fire HA event for DTC faults (only on change, gas appliances only)
            # Android behaviour: only publish DTC for devices with "gas" in name
            prev_dtc = self._last_dtc_codes.get(key, 0)
            self._last_dtc_codes[key] = event.dtc_code
            if event.dtc_code != prev_dtc and event.dtc_code and dtc_is_fault(event.dtc_code):
                device_name = self.device_name(event.table_id, event.device_id)
                dtc_name = dtc_get_name(event.dtc_code)
                is_gas = "gas" in device_name.lower()
                if is_gas:
                    _LOGGER.warning(
                        "DTC fault on %s: code=%d (%s)",
                        device_name, event.dtc_code, dtc_name,
                    )
                    self.hass.bus.async_fire(
                        "onecontrol_dtc_fault",
                        {
                            "device_key": key,
                            "device_name": device_name,
                            "dtc_code": event.dtc_code,
                            "dtc_name": dtc_name,
                            "table_id": event.table_id,
                            "device_id": event.device_id,
                        },
                    )
                else:
                    _LOGGER.debug(
                        "DTC on %s (non-gas, ignored): code=%d (%s)",
                        device_name, event.dtc_code, dtc_name,
                    )

        elif isinstance(event, DimmableLight):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping DimmableLight with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.dimmable_lights[key] = event
                if event.brightness > 0:
                    self._last_known_dimmable_brightness[key] = event.brightness
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, RgbLight):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping RgbLight with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.rgb_lights[key] = event
                # Only persist non-zero color.
                if event.is_on:
                    self._last_known_rgb_color[key] = (event.red, event.green, event.blue)
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, CoverStatus):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping CoverStatus with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.covers[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, list):
            # Multi-item events: HvacZone list, TankLevel list, DeviceMetadata list
            for item in event:
                if isinstance(item, HvacZone):
                    self._handle_hvac_zone(item)
                elif isinstance(item, TankLevel):
                    if is_valid_device_id(item.device_id):
                        key = _device_key(item.table_id, item.device_id)
                        self.tanks[key] = item
                        _LOGGER.info("Stored tank %s: level=%d%%", key, item.level)
                        self._ensure_metadata_for_table(item.table_id)
                    else:
                        _LOGGER.debug("Skipping TankLevel with invalid device_id=0x%02x", item.device_id)
                elif isinstance(item, DeviceMetadata):
                    self._process_metadata(item)

        elif isinstance(event, TankLevel):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping TankLevel with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.tanks[key] = event
                _LOGGER.debug("Stored single tank %s: level=%d%%", key, event.level)
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, HvacZone):
            if is_valid_device_id(event.device_id):
                self._handle_hvac_zone(event)
            else:
                _LOGGER.debug("Skipping HvacZone with invalid device_id=0x%02x", event.device_id)

        elif isinstance(event, DeviceOnline):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping DeviceOnline with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.device_online[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, SystemLockout):
            self.system_lockout_level = event.lockout_level
            _LOGGER.debug(
                "SystemLockout: level=%d table=%d devices=%d",
                event.lockout_level, event.table_id, event.device_count,
            )

        elif isinstance(event, DeviceLock):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping DeviceLock with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.device_locks[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, GeneratorStatus):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping GeneratorStatus with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.generators[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, HourMeter):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping HourMeter with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.hour_meters[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, LevelerStatus):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping LevelerStatus with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.levelers[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, TankAlert):
            if not is_valid_device_id(event.device_id):
                _LOGGER.debug("Skipping TankAlert with invalid device_id=0x%02x", event.device_id)
            else:
                key = _device_key(event.table_id, event.device_id)
                self.tank_alerts[key] = event
                self._ensure_metadata_for_table(event.table_id)

        elif isinstance(event, RealTimeClock):
            self.rtc = event

        # ── Notify entity callbacks ───────────────────────────────────
        for cb in self._event_callbacks:
            try:
                cb(event)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in event callback")

        # ── Trigger HA state update ───────────────────────────────────
        self.async_set_updated_data(self._build_data())

    def _process_metadata(self, meta: DeviceMetadata) -> None:
        """Store metadata and resolve friendly name."""
        if meta.function_name == 0:
            key = _device_key(meta.table_id, meta.device_id)
            _LOGGER.debug(
                "Ignoring invalid metadata entry %s with function 0x0000",
                key.upper(),
            )
            return

        key = _device_key(meta.table_id, meta.device_id)
        self._metadata_raw[key] = meta
        name = get_friendly_name(meta.function_name, meta.function_instance)
        self.device_names[key] = name
        self._metadata_loaded_tables.add(meta.table_id)
        # Record the CRC for the gateway's primary table so reconnects can skip
        # re-requesting metadata when the CRC hasn't changed.
        if (
            self.gateway_info is not None
            and meta.table_id == self.gateway_info.table_id
            and self.gateway_info.device_metadata_table_crc != 0
        ):
            self._last_metadata_crc = self.gateway_info.device_metadata_table_crc
        _LOGGER.info(
            "Metadata: %s → func=%d inst=%d → %s",
            key.upper(), meta.function_name, meta.function_instance, name,
        )

    async def _async_seed_silent_devices(self, table_id: int) -> None:
        """Seed switch entities for relay-type devices that never emit BLE events.

        After waiting _METADATA_SEED_DELAY_S for the initial BLE event burst to
        settle, any metadata entry whose function code is in
        _RELAY_SEED_FUNCTION_CODES and that still has no discovered relay state
        receives a RelayStatus(is_on=False) stub so switch.py can create an entity.

        All other device types (lights, covers, levelers, …) are silently skipped.
        They will appear once the gateway emits a real event for them; until then,
        no entity is created.  This prevents misclassified entities for devices
        whose event type (relay vs dimmable vs RGB) we cannot determine from the
        function code alone.
        """
        await asyncio.sleep(_METADATA_SEED_DELAY_S)

        for key, meta in list(self._metadata_raw.items()):
            if meta.table_id != table_id:
                continue
            if meta.function_name not in _RELAY_SEED_FUNCTION_CODES:
                continue
            # Skip invalid device IDs
            if not is_valid_device_id(meta.device_id):
                _LOGGER.debug("Skipping relay seed for invalid device_id=0x%02x", meta.device_id)
                continue
            # Already discovered via a live relay event — skip.
            if key in self.relays:
                continue
            device_name = self.device_names.get(key, key)
            stub = RelayStatus(
                table_id=meta.table_id,
                device_id=meta.device_id,
                is_on=False,
            )
            self.relays[key] = stub
            _LOGGER.info(
                "Seeding silent relay entity for %s (func=%d) from metadata",
                device_name,
                meta.function_name,
            )
            for cb in self._event_callbacks:
                try:
                    cb(stub)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Error in event callback during device seed")

    async def _async_seed_silent_tanks(self, table_id: int) -> None:
        """Seed stub tank entities from metadata for common tank types.

        Seeds TankLevel stubs for function codes 67 (Fresh), 68 (Grey), and 69 (Black)
        so that tank entities appear in the UI even if the tank hasn't broadcast a
        level update yet. This ensures all expected tanks are visible immediately.
        """
        await asyncio.sleep(_METADATA_SEED_DELAY_S)

        for key, meta in list(self._metadata_raw.items()):
            if meta.table_id != table_id:
                continue
            if meta.function_name not in _TANK_SEED_FUNCTION_CODES:
                continue
            # Skip invalid device IDs
            if not is_valid_device_id(meta.device_id):
                _LOGGER.debug("Skipping tank seed for invalid device_id=0x%02x", meta.device_id)
                continue
            # Already discovered via a live tank event — skip.
            if key in self.tanks:
                continue
            device_name = self.device_names.get(key, key)
            stub = TankLevel(
                table_id=meta.table_id,
                device_id=meta.device_id,
                level=0,  # Start at 0% until real sensor data is received
            )
            self.tanks[key] = stub
            _LOGGER.info(
                "Seeding silent tank entity for %s (func=%d) from metadata",
                device_name,
                meta.function_name,
            )
            for cb in self._event_callbacks:
                try:
                    cb(stub)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Error in event callback during tank seed")

    def _build_data(self) -> dict[str, Any]:
        """Build the coordinator data dict consumed by entities."""
        data: dict[str, Any] = {
            "connected": self._connected,
            "authenticated": self._authenticated,
        }
        if self.rv_status:
            data["voltage"] = self.rv_status.voltage
            data["temperature"] = self.rv_status.temperature
        if self.gateway_info:
            data["table_id"] = self.gateway_info.table_id
            data["device_count"] = self.gateway_info.device_count
        return data

    # ------------------------------------------------------------------
    # Disconnect callback + automatic reconnection
    # ------------------------------------------------------------------

    @callback
    def _on_disconnect(self, client: BleakClient) -> None:
        """Handle unexpected BLE disconnect — schedule reconnect with backoff."""
        _LOGGER.debug("OneControl %s disconnected (instance=%s)", self.address, self._instance_tag)
        self._stop_heartbeat()
        self.connection_source = None
        self._connected = False
        self._authenticated = False
        self._decoder.reset()
        self._identity_wait_started.clear()
        self._metadata_requested_tables.clear()
        self._metadata_loaded_tables.clear()
        self._metadata_rejected_tables.clear()
        self._metadata_retry_counts.clear()
        self._metadata_retry_pending.clear()
        self._pending_metadata_cmdids.clear()
        self._pending_metadata_entries.clear()
        self._pending_get_devices_cmdids.clear()
        self._get_devices_loaded_tables.clear()
        self._get_devices_reject_counts.clear()
        self._cancel_startup_bootstrap()
        self._unknown_command_counts.clear()
        self._initial_get_devices_sent = False
        self._has_can_write = False
        self._is_can_ble = False
        # _can_device_types, _invalid_can_sources and _can_ble_confirmed are
        # deliberately NOT cleared here.  They describe the IDS-CAN bus topology
        # and the gateway's CAN-BLE identity — learned facts that must SURVIVE
        # the X180T's frequent (~5-10s) disconnect/reconnect cycles.  Clearing
        # them on every disconnect dropped DEVICE_STATUS frames for a full
        # broadcast cycle after each reconnect and defeated data_healthy()'s 30s
        # staleness window (which depends on _can_ble_confirmed staying True
        # between cycles), causing entities to flicker "unavailable" — the
        # "stale connection" symptom.  The per-source protocol versions are
        # kept for the same reason.  Per-source lockout levels are dropped: a
        # node that left the bus while reporting lockout would otherwise pin the
        # aggregate high for good, and live nodes re-report within a cycle.
        self._can_lockout_by_source.clear()
        # Tear down any open REMOTE_CONTROL session — will be re-opened on next connect.
        self._can_read_subscribed = False
        self._can_local_host_claimed = False
        self._can_local_host_identity_last_tx = 0.0
        self._rc_session_open = False
        self._rc_session_target = None
        if self._rc_session_seed_future and not self._rc_session_seed_future.done():
            self._rc_session_seed_future.cancel()
        if self._rc_session_key_future and not self._rc_session_key_future.done():
            self._rc_session_key_future.cancel()
        if self._rc_heartbeat_task and not self._rc_heartbeat_task.done():
            self._rc_heartbeat_task.cancel()
        self._rc_heartbeat_task = None
        # Keep _rc_session_dirty: the device keeps the session, so it still has
        # to be released once the link is back.
        self._stop_rc_session_janitor()
        if self._can_keepalive_task and not self._can_keepalive_task.done():
            _LOGGER.debug("Cancelling CAN keepalive task on disconnect")
            self._can_keepalive_task.cancel()
        self._can_keepalive_task = None
        # Cover repeaters self-heal on reconnect — no longer cancelled here
        self._pin_dbus_succeeded = False
        self._push_button_dbus_ok = False
        # PIN agent context is cleaned up inside _finish_connect; if somehow
        # still set here, schedule async cleanup (callback is synchronous).
        if self._pin_agent_ctx:
            ctx = self._pin_agent_ctx
            self._pin_agent_ctx = None
            self.hass.async_create_task(ctx.cleanup())

        self.async_set_updated_data(self._build_data())

        # Schedule automatic reconnection with exponential backoff — unless this
        # coordinator has been torn down (terminal close).  Without this guard the
        # client.disconnect() inside async_disconnect would re-arm a reconnect and
        # the unloaded instance would keep running as a zombie.
        if not self._closed:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        """Schedule a reconnect attempt with exponential backoff.

        Cancels any in-progress reconnect timer and restarts it.  This debounces
        rapid _on_disconnect calls that fire during BRC internal retries and
        prevents multiple concurrent reconnect coroutines from racing each other
        into BlueZ's "InProgress" error state.
        """
        if self._closed:
            return
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()

        self._reconnect_generation += 1
        generation = self._reconnect_generation
        
        # For CAN BLE gateways, add extra delay on first reconnect to let BlueZ settle
        # after the disconnect. CAN BLE disconnects can leave BlueZ in "InProgress" state
        # if we reconnect too quickly.
        if self._awaiting_connect_press and self._recent_pairing_hang():
            # Connect is pressed (the gateway just accepted a pairing and
            # hung): retry while its window is still open.
            delay = _PAIRING_HANG_RETRY_S
        elif self._awaiting_connect_press:
            # Pairing is gone; only Connect on the panel brings it back.  Try
            # now and then, plus at once when the pairing window opens.
            delay = _AWAITING_CONNECT_RETRY_S
        elif self._can_ble_confirmed and self._consecutive_failures == 0:
            delay = 0.5 if self._cover_command_tasks else 2.0  # Reduce delay when covers are active
            _LOGGER.debug(
                "CAN BLE disconnect detected — delaying reconnect by %.1fs to allow BlueZ cleanup",
                delay
            )
        else:
            backoff_exponent = min(self._consecutive_failures, 10)
            delay = min(
                RECONNECT_BACKOFF_BASE * (2 ** backoff_exponent),
                RECONNECT_BACKOFF_CAP,
            )
        
        self._consecutive_failures += 1
        _LOGGER.debug(
            "Scheduling reconnect in %.0fs (attempt %d, gen=%d, instance=%s)",
            delay, self._consecutive_failures, generation, self._instance_tag,
        )
        # A background task: Home Assistant's startup does not wait for it
        # (a gateway refusing every connection held startup for 5 minutes,
        # issue #24).
        self._reconnect_task = self.hass.async_create_background_task(
            self._reconnect_with_delay(delay, generation),
            f"ha_onecontrol reconnect {self.address}",
        )

    async def _reconnect_with_delay(self, delay: float, generation: int) -> None:
        """Wait then attempt reconnection."""
        try:
            await asyncio.sleep(delay)
            if self._closed:
                return
            if generation != self._reconnect_generation:
                _LOGGER.debug(
                    "Skipping stale reconnect task (gen=%d current=%d instance=%s)",
                    generation, self._reconnect_generation, self._instance_tag,
                )
                return
            if self._connected:
                return  # Already reconnected by another path

            # For PIN gateways, remove stale bond after 3 consecutive failures
            # (suggests the bond keys are out of sync with the gateway).  Not
            # when the last failure was only the bonded adapter being unable to
            # take the connection — that is no evidence against the bond.
            if (
                self.is_pin_gateway
                and not self._pin_refused
                and self._consecutive_failures >= 3
                and self._consecutive_failures % 3 == 0
            ):
                _LOGGER.info(
                    "PIN gateway: %d failures — removing possibly stale bond",
                    self._consecutive_failures,
                )
                await self._remove_stale_bond()

            _LOGGER.debug(
                "Attempting reconnection to %s (gen=%d, instance=%s)...",
                self.address, generation, self._instance_tag,
            )
            await self.async_connect()
            if self._closed:
                return
            # Reset backoff only when the connection is actually usable
            # (authenticated, or bonded for PIN gateways).  If async_connect
            # returned without raising but we're not authenticated, we consider
            # it a partial failure and keep the backoff counter intact.
            if self._authenticated or self._pin_dbus_succeeded:
                self._consecutive_failures = 0
                _LOGGER.debug("Reconnected to %s (instance=%s)", self.address, self._instance_tag)
            else:
                _LOGGER.warning(
                    "async_connect returned but %s is not authenticated — "
                    "keeping backoff counter (%d)",
                    self.address, self._consecutive_failures,
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _LOGGER.warning("Reconnect failed: %s", exc)
            # Schedule next attempt with increased backoff
            self._schedule_reconnect()

    def _cancel_reconnect(self) -> None:
        """Cancel any pending reconnect task."""
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            self._reconnect_task = None

    # ------------------------------------------------------------------
    # DataUpdateCoordinator._async_update_data (fallback / heartbeat)
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Called by the coordinator on its polling interval (if set)."""
        # IDS-CAN BLE gateways manage reconnection via _schedule_reconnect;
        # polling-based reconnects here would race with the backoff scheduler and cause
        # spurious entity refreshes every 5s.  Skip the connect attempt for these devices.
        # Nor while waiting for Connect: this poll runs every 5 s and would
        # bypass the slower retry (issue #24).
        if (
            not self._can_ble_confirmed
            and not self._connected
            and not self._awaiting_connect_press
        ):
            try:
                await self.async_connect()
            except BleakError as exc:
                _LOGGER.warning("Reconnect failed: %s", exc)
        elif (
            self._awaiting_connect_press
            and not self._connected
            and not self._closed
            and not self._connect_lock.locked()
            and (self._reconnect_task is None or self._reconnect_task.done())
        ):
            # Waiting for Connect, the slow retry is the only thing that
            # reconnects; if its chain broke (an attempt cancelled by a
            # disconnect without a new one scheduled), restart it.
            _LOGGER.debug("No retry pending while waiting for Connect — scheduling one")
            self._schedule_reconnect()
        return self._build_data()
