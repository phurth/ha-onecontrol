"""Constants for the OneControl BLE integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DOMAIN = "ha_onecontrol"

# ---------------------------------------------------------------------------
# BLE Service & Characteristic UUIDs
# ---------------------------------------------------------------------------
UUID_BASE = "-0200-a58e-e411-afe28044e62c"

AUTH_SERVICE_UUID = f"00000010{UUID_BASE}"
SEED_CHAR_UUID = f"00000011{UUID_BASE}"
UNLOCK_STATUS_CHAR_UUID = f"00000012{UUID_BASE}"
KEY_CHAR_UUID = f"00000013{UUID_BASE}"

DATA_SERVICE_UUID = f"00000030{UUID_BASE}"
DATA_WRITE_CHAR_UUID = f"00000033{UUID_BASE}"
DATA_READ_CHAR_UUID = f"00000034{UUID_BASE}"

CAN_WRITE_CHAR_UUID = f"00000001{UUID_BASE}"
CAN_READ_CHAR_UUID = f"00000002{UUID_BASE}"
CAN_VERSION_CHAR_UUID = f"00000004{UUID_BASE}"
PASSWORD_UNLOCK_CHAR_UUID = f"00000005{UUID_BASE}"

X180T_DISCOVERY_SERVICE_UUID = f"0000000f{UUID_BASE}"

# ---------------------------------------------------------------------------
# Manufacturer / Advertisement
# ---------------------------------------------------------------------------
LIPPERT_MANUFACTURER_ID = 0x0499        # 1177 decimal — Lippert Components
LIPPERT_MANUFACTURER_ID_ALT = 0x05C7   # 1479 decimal — LCI X4T2 / PIN-based gateway variant
GATEWAY_NAME_PREFIX = "LCIRemote"      # All known gateway models advertise this name prefix

# Official IDS-CAN product and device identifiers
X180T_PRODUCT_ID = 163  # MULTIFUNCTION_UNITY_X180T_ASSEMBLY
ONECONTROL_ANDROID_MOBILE_APP_PRODUCT_ID = 46
ANDROID_MOBILE_DEVICE_TYPE = 22

# ---------------------------------------------------------------------------
# TEA Encryption Constants (public / standard)
# ---------------------------------------------------------------------------
TEA_DELTA: int = 0x9E3779B9  # Standard TEA delta
TEA_ROUNDS: int = 32

# Proprietary key-schedule and cipher constants are intentionally NOT stored
# here in plaintext.  They are derived at runtime in protocol/tea.py.

# ---------------------------------------------------------------------------
# Default gateway PIN (from sticker)
# ---------------------------------------------------------------------------
DEFAULT_GATEWAY_PIN = "000000"

# ---------------------------------------------------------------------------
# Timing (seconds)
# ---------------------------------------------------------------------------
UNLOCK_VERIFY_DELAY = 0.5
NOTIFICATION_ENABLE_DELAY = 0.2
BLE_MTU_SIZE = 185
HEARTBEAT_INTERVAL = 5.0  # GetDevices keepalive (Android: 5000ms)
LOCKOUT_CLEAR_THROTTLE = 5.0  # Minimum time between lockout clear attempts
RECONNECT_BACKOFF_BASE = 5.0  # Initial reconnect delay (doubles per failure)
RECONNECT_BACKOFF_CAP = 120.0  # Maximum reconnect delay
STALE_CONNECTION_TIMEOUT = 300.0  # 5 min without events → force reconnect

# ---------------------------------------------------------------------------
# Event Types (MyRvLink Protocol — first byte of decoded COBS frame)
# ---------------------------------------------------------------------------
EVENT_GATEWAY_INFORMATION = 0x01
EVENT_DEVICE_COMMAND = 0x02
EVENT_DEVICE_ONLINE_STATUS = 0x03
EVENT_DEVICE_LOCK_STATUS = 0x04
EVENT_RELAY_BASIC_LATCHING_1 = 0x05
EVENT_RELAY_BASIC_LATCHING_2 = 0x06
EVENT_RV_STATUS = 0x07
EVENT_DIMMABLE_LIGHT = 0x08
EVENT_RGB_LIGHT = 0x09
EVENT_GENERATOR_GENIE = 0x0A
EVENT_HVAC_STATUS = 0x0B
EVENT_TANK_SENSOR = 0x0C
EVENT_HBRIDGE_1 = 0x0D
EVENT_HBRIDGE_2 = 0x0E
EVENT_HOUR_METER = 0x0F
EVENT_LEVELER = 0x10
EVENT_SESSION_STATUS = 0x1A
EVENT_TANK_SENSOR_V2 = 0x1B
EVENT_TANK_ALERT = 0x1C
EVENT_REAL_TIME_CLOCK = 0x20

# ---------------------------------------------------------------------------
# Command Types (for outbound command builder)
# ---------------------------------------------------------------------------
CMD_GET_DEVICES = 0x01
CMD_GET_DEVICES_METADATA = 0x02
CMD_ACTION_SWITCH = 0x40
CMD_ACTION_HBRIDGE = 0x41
CMD_ACTION_GENERATOR = 0x42
CMD_ACTION_DIMMABLE = 0x43
CMD_ACTION_RGB = 0x44
CMD_ACTION_HVAC = 0x45
CMD_ACTION_GENERATOR_PRIME = 0x46  # GeneratorGenie prime (fuel pump prime before start)

HVAC_MODE_OFF = 0
HVAC_MODE_HEAT = 1
HVAC_MODE_COOL = 2
HVAC_MODE_HEAT_COOL = 3
HVAC_MODE_SCHEDULE = 4  # Programmed schedule mode

HVAC_FAN_AUTO = 0
HVAC_FAN_HIGH = 1
HVAC_FAN_LOW = 2

# Pending command guard windows (seconds) — match Android plugin constants
HVAC_PENDING_WINDOW_S = 8.0           # suppress stale echoes after mode/fan command
HVAC_SETPOINT_PENDING_WINDOW_S = 20.0  # wider window for setpoint changes (+ retries)
HVAC_PRESET_PENDING_WINDOW_S = 70.0   # extended guard for preset (delayed echoes arrive 30-60s later)

# Setpoint debounce and retry
HVAC_SETPOINT_DEBOUNCE_S = 0.25
HVAC_SETPOINT_RETRY_DELAY_S = 5.0
HVAC_SETPOINT_MAX_RETRIES = 3

# Relay switch optimistic-state guard window
SWITCH_STATE_GUARD_S = 1.0

# Observed capability bitmask bits (accumulated from status events)
HVAC_CAP_GAS = 0x01
HVAC_CAP_AC = 0x02
HVAC_CAP_HEAT_PUMP = 0x04
HVAC_CAP_MULTISPEED_FAN = 0x08
HVAC_CAP_ELECTRIC_HEAT = 0x10  # Electric heat (distinct from gas)

# Heat source preset names (match Android / HA climate preset_mode)
HVAC_PRESET_GAS = "Prefer Gas"
HVAC_PRESET_HEAT_PUMP = "Prefer Heat Pump"
HVAC_PRESET_NONE = "none"

# ---------------------------------------------------------------------------
# Cover status byte values (state-only, no commands — INTERNALS.md § Cover)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Metadata protocol constants (INTERNALS.md § Device Metadata Retrieval)
# ---------------------------------------------------------------------------
METADATA_PROTOCOL_HOST = 1
METADATA_PROTOCOL_IDS_CAN = 2
METADATA_PAYLOAD_SIZE_FULL = 17

# ---------------------------------------------------------------------------
# Config entry data keys
# ---------------------------------------------------------------------------
CONF_GATEWAY_PIN = "gateway_pin"
CONF_BLUETOOTH_PIN = "bluetooth_pin"
CONF_PAIRING_METHOD = "pairing_method"
CONF_BONDED_SOURCE = "bonded_source"
CONF_GATEWAY_FAMILY = "gateway_family"
CONF_ADVERTISED_GATEWAY_VERSION = "advertised_gateway_version"
# Cover control is opt-in, as two separate paths (both off by default):
# * timed: Home Assistant's standard open/close runs the motor for a travel time;
# * hold-to-run: ha_onecontrol.hold_cover runs it only while hold calls keep coming.
# Cover entities exist when either is on. The legacy single switch below
# (before 1.0.62) meant timed control and is migrated on the next options save.
CONF_ENABLE_TIMED_COVER_CONTROL = "enable_timed_cover_control"
CONF_ENABLE_HOLD_COVER_CONTROL = "enable_hold_cover_control"
CONF_ENABLE_COVER_CONTROL = "enable_cover_control"


def cover_control_modes(options: Mapping[str, Any]) -> tuple[bool, bool]:
    """(timed, hold-to-run) cover control as enabled in an entry's options."""
    if CONF_ENABLE_TIMED_COVER_CONTROL in options:
        timed = bool(options.get(CONF_ENABLE_TIMED_COVER_CONTROL))
    else:
        timed = bool(options.get(CONF_ENABLE_COVER_CONTROL))
    return timed, bool(options.get(CONF_ENABLE_HOLD_COVER_CONTROL))


# Fallback cover travel time (seconds): how long one open/close press runs the
# motor when a cover has no per-cover override.  This is what a user tunes per
# coach.  The key name is historical (it started as the safety bound); its
# meaning is now "travel time" — the actual failsafe bound is derived, below.
CONF_COVER_SAFETY_TIMEOUT = "cover_safety_timeout"
# Per-cover travel-time overrides, optionally per-direction, keyed by the
# "tt:dd" cover key (e.g. {"0c:06": {"extend": 30.0, "retract": 28.0}}).
# Only presented and applied while cover control is enabled.
CONF_COVER_TRAVEL = "cover_travel"
# Options-flow field names for one cover's travel times.  Fixed names (rather
# than the cover key embedded in the name) so every field has a translatable
# label; the cover being edited is named in the step description instead.
CONF_COVER_TRAVEL_EXTEND = "extend"
CONF_COVER_TRAVEL_RETRACT = "retract"
# Options-flow tick box: walk the per-cover pages at all.  Not persisted — it
# only decides whether this save visits the per-cover pages.
CONF_CONFIGURE_COVER_TRAVEL = "configure_cover_travel"

# Per-zone climate settings, keyed by the zone's identity token (function name
# + instance, e.g. "fn00c0_00"; the "tt:dd" address key on installs that key
# entities by address):
#   {"fn00c0_00": {"modes": ["heat", "cool", "heat_cool"], "min_temp": 47,
#                  "max_temp": 95, "heat_sources": ["gas", "heat_pump"]}}
# A zone without an entry keeps every mode, the default setpoint range, and
# heat-source presets driven by learned capability alone.
CONF_CLIMATE_ZONES = "climate_zones"
CONF_ZONE_MODES = "modes"
CONF_ZONE_HEAT_SOURCES = "heat_sources"
CONF_ZONE_MIN_TEMP = "min_temp"
CONF_ZONE_MAX_TEMP = "max_temp"
# Options-flow tick box: walk the per-zone pages at all.  Not persisted.
CONF_CONFIGURE_CLIMATE_ZONES = "configure_climate_zones"
# Options-flow field names for one zone's allowed modes.  One tick box per mode
# so every field has a translatable label.
CONF_ZONE_ALLOW_HEAT = "allow_heat"
CONF_ZONE_ALLOW_COOL = "allow_cool"
CONF_ZONE_ALLOW_HEAT_COOL = "allow_heat_cool"
CONF_ZONE_ALLOW_AUTO = "allow_auto"
# Options-flow field names for the heat sources a zone is known to have.
CONF_ZONE_HAS_GAS = "has_gas"
CONF_ZONE_HAS_HEAT_PUMP = "has_heat_pump"

# HVAC modes a zone can offer besides Off, as Home Assistant HVACMode values,
# in display order.  "auto" is the thermostat's schedule mode.
HVAC_ZONE_MODES = ("heat", "cool", "heat_cool", "auto")
# Heat sources a zone can be declared to have, in display order.  Each one
# makes its "Prefer …" preset available without waiting for it to be learned.
HVAC_ZONE_HEAT_SOURCES = ("gas", "heat_pump")
# Setpoint range (°F) offered when a zone has no stored limits.
DEFAULT_HVAC_MIN_TEMP_F = 40
DEFAULT_HVAC_MAX_TEMP_F = 95

# Default cover travel time (seconds) when neither a per-cover nor a
# per-direction override is set.  Preserves the pre-option behaviour.
DEFAULT_COVER_SAFETY_TIMEOUT = 6.0

# Derived cover safety ceiling — the failsafe bound on the repeater.  The
# ceiling is travel + clamp(0.2 * travel, COVER_CEILING_MIN_PAD_S,
# COVER_CEILING_MAX_PAD_S), hard-capped at COVER_CEILING_CAP_S.  It is derived,
# never entered by hand, and is enforced OUTSIDE the repeater loop via
# asyncio.timeout so a wedged loop still force-stops the motor.
COVER_CEILING_MIN_PAD_S = 2.0
COVER_CEILING_MAX_PAD_S = 5.0
COVER_CEILING_CAP_S = 90.0
# Hold-to-run moves (ha_onecontrol.hold_cover) ignore the travel time: the hold
# itself is the dead-man control. This hard cap is the only other limit.
COVER_HOLD_MAX_S = 120.0

# Bound on getting a cover motor STARTED (link up + REMOTE_CONTROL session +
# first COMMAND written).  Opening the session takes anything from under a
# second to ~3.5s on the BLE gateway, and that time must not come out of the
# user's travel time — so the travel clock starts at the first COMMAND written
# and this separate bound covers everything before it.
COVER_START_TIMEOUT_S = 10.0

# Hard bound on a failsafe STOP write.  The failsafe paths run precisely when
# something already failed (possibly a hung write), so an unbounded await there
# would keep the session release and the task teardown from ever running.
COVER_STOP_TIMEOUT_S = 2.0

# A REMOTE_CONTROL session belongs to whoever opened it until it is explicitly
# closed, and the device keeps it even when the BLE link drops — so a session
# that is opened and forgotten leaves the coach's physical panel locked out of
# that device.  Sessions are therefore reaped once they are no longer doing
# anything, but the device's own feedback decides how soon: the panel is refused
# for as long as we hold the session, so the window wants to be as short as the
# command needs, not as long as the confirmation window happens to be.

# Grace after a COMMAND that was confirmed from DEVICE_STATUS — the device has
# already applied the change, so the session only has to outlive the write.
RC_SESSION_CONFIRMED_RELEASE_S = 0.75

# Grace when nothing confirmed the command (no DEVICE_STATUS seen, or the state
# never matched).  Still short: unconfirmed does not mean in-flight.
RC_SESSION_IDLE_RELEASE_S = 2.0

# How often the session janitor looks for sessions nothing is using.
RC_SESSION_JANITOR_INTERVAL_S = 0.5

# Hard bound on a session release during teardown: the release runs when the
# link is already being torn down, so it must not be able to hold up unloading.
RC_SESSION_RELEASE_TIMEOUT_S = 2.0

GATEWAY_FAMILY_LEGACY = "legacy"
GATEWAY_FAMILY_X180T = "x180t_can_ble"
