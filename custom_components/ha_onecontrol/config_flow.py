"""Config flow for OneControl BLE integration."""

from __future__ import annotations

import logging
import math
from typing import Any

import voluptuous as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS

from .const import (
    CONF_ADVERTISED_GATEWAY_VERSION,
    CONF_BLUETOOTH_PIN,
    CONF_CLIMATE_ZONES,
    CONF_CONFIGURE_CLIMATE_ZONES,
    CONF_ENABLE_COVER_CONTROL,
    CONF_ENABLE_HOLD_COVER_CONTROL,
    CONF_ENABLE_TIMED_COVER_CONTROL,
    CONF_GATEWAY_FAMILY,
    CONF_CONFIGURE_COVER_TRAVEL,
    CONF_COVER_SAFETY_TIMEOUT,
    CONF_COVER_TRAVEL,
    CONF_COVER_TRAVEL_EXTEND,
    CONF_COVER_TRAVEL_RETRACT,
    CONF_GATEWAY_PIN,
    CONF_PAIRING_METHOD,
    CONF_ZONE_ALLOW_AUTO,
    CONF_ZONE_ALLOW_COOL,
    CONF_ZONE_ALLOW_HEAT,
    CONF_ZONE_ALLOW_HEAT_COOL,
    CONF_ZONE_HAS_GAS,
    CONF_ZONE_HAS_HEAT_PUMP,
    CONF_ZONE_MAX_TEMP,
    CONF_ZONE_MIN_TEMP,
    DEFAULT_HVAC_MAX_TEMP_F,
    DEFAULT_HVAC_MIN_TEMP_F,
    DEFAULT_COVER_SAFETY_TIMEOUT,
    DEFAULT_GATEWAY_PIN,
    DOMAIN,
    GATEWAY_FAMILY_LEGACY,
    GATEWAY_FAMILY_X180T,
    cover_control_modes,
    GATEWAY_NAME_PREFIX,
    LIPPERT_MANUFACTURER_ID,
    LIPPERT_MANUFACTURER_ID_ALT,
    X180T_DISCOVERY_SERVICE_UUID,
)
from .climate_zones import (
    ZoneSettings,
    stored_zone_overrides,
    zone_override,
    zone_settings,
)
from .protocol.advertisement import PairingMethod, parse_gateway_advertisement

_LOGGER = logging.getLogger(__name__)

# Sentinel shown when the advertisement can't tell us the pairing method (legacy
# gateways).  Forces the user to choose explicitly rather than letting the form
# silently default to its first option (push-to-pair), which mislabeled PIN
# gateways that expose a Connect button but pair with a PIN.
_PAIRING_METHOD_UNSET = "unset"


# Optional per-cover travel-time field: blank means "use the fallback".
# Kept module-level and built from voluptuous primitives so the form schema can
# be serialised for the frontend — a plain Python validator cannot be.
_COVER_TRAVEL_FIELD = vol.Any(
    None, vol.All(vol.Coerce(float), vol.Range(min=1.0, max=60.0))
)


# One climate zone's setpoint limit (°F).  Module-level and built from
# voluptuous primitives for the same reason as the travel-time field.
_ZONE_TEMP_FIELD = vol.All(
    vol.Coerce(int),
    vol.Range(min=DEFAULT_HVAC_MIN_TEMP_F, max=DEFAULT_HVAC_MAX_TEMP_F),
)

# Options-flow tick box → stored mode name, in display order.
_ZONE_MODE_FIELDS = (
    (CONF_ZONE_ALLOW_HEAT, "heat"),
    (CONF_ZONE_ALLOW_COOL, "cool"),
    (CONF_ZONE_ALLOW_HEAT_COOL, "heat_cool"),
    (CONF_ZONE_ALLOW_AUTO, "auto"),
)
# Options-flow tick box → stored heat source name, in display order.
_ZONE_HEAT_SOURCE_FIELDS = (
    (CONF_ZONE_HAS_GAS, "gas"),
    (CONF_ZONE_HAS_HEAT_PUMP, "heat_pump"),
)


def _as_travel_seconds(value: object) -> float | None:
    """Coerce a travel-time value to seconds, or ``None`` when it is unset.

    Deliberately tolerant: values arrive both from the form and from stored
    options, and a malformed one must fall back to the default travel time
    rather than fail the flow.  Out-of-range values are clamped here as well as
    in the form schema, because the stored copy is not re-validated.
    """
    if value is None or value == "":
        return None
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    return max(1.0, min(60.0, seconds))


class OneControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OneControl."""

    # Must match the highest version async_migrate_entry produces.  Home
    # Assistant refuses to load an entry whose stored version is ahead of this
    # number, so a migration ladder that outruns it strands upgraded installs
    # on their second restart.
    VERSION = 4

    def __init__(self) -> None:
        """Initialise flow state."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._address: str | None = None
        self._name: str | None = None
        self._pairing_method: PairingMethod = PairingMethod.UNKNOWN
        self._gateway_family: str = GATEWAY_FAMILY_LEGACY
        self._advertised_gateway_version: str | None = None
        # Pre-fill values when reconfiguring an existing entry.
        self._current_gateway_pin: str | None = None
        self._current_bt_pin: str = ""

    def _set_discovery_info(self, discovery_info: BluetoothServiceInfoBleak) -> None:
        """Store discovery info and parse official advertisement metadata."""
        self._discovery_info = discovery_info
        self._address = discovery_info.address
        self._name = discovery_info.name or f"OneControl {discovery_info.address}"

        capabilities = parse_gateway_advertisement(
            discovery_info.manufacturer_data,
            discovery_info.service_uuids,
        )
        self._pairing_method = capabilities.pairing_method
        self._gateway_family = (
            GATEWAY_FAMILY_X180T if capabilities.is_x180t else GATEWAY_FAMILY_LEGACY
        )
        self._advertised_gateway_version = capabilities.advertised_gateway_version

        _LOGGER.info(
            "OneControl advertisement %s: family=%s method=%s pairing_enabled=%s "
            "push_button=%s tlv=%s ble_capability=%s advertised_gateway_version=%s "
            "services=%s manufacturer_data=%s",
            discovery_info.address,
            self._gateway_family,
            capabilities.pairing_method.value,
            capabilities.pairing_enabled,
            capabilities.supports_push_to_pair,
            capabilities.uses_modern_tlv,
            capabilities.ble_capability.name if capabilities.ble_capability else None,
            capabilities.advertised_gateway_version,
            discovery_info.service_uuids,
            discovery_info.manufacturer_data,
        )

    # ------------------------------------------------------------------
    # Bluetooth discovery entry point
    # ------------------------------------------------------------------

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a device discovered via Bluetooth."""
        _LOGGER.debug(
            "OneControl device discovered: %s (%s)",
            discovery_info.name,
            discovery_info.address,
        )

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        self._set_discovery_info(discovery_info)

        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_pairing_method()

    # ------------------------------------------------------------------
    # User-initiated flow (manual add)
    # ------------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user."""
        if user_input is not None:
            # User picked a device from the list
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address)
            self._abort_if_unique_id_configured()

            self._address = address

            # Find the discovery info for this address
            for info in async_discovered_service_info(self.hass):
                if info.address == address:
                    self._set_discovery_info(info)
                    break
            else:
                self._name = f"OneControl {address}"

            return await self.async_step_pairing_method()

        # Build a list of discovered OneControl gateways.
        # Match on either known manufacturer ID or the "LCIRemote" name prefix
        # to cover gateway variants that advertise a different company ID.
        devices: dict[str, str] = {}
        for info in async_discovered_service_info(self.hass):
            if (
                LIPPERT_MANUFACTURER_ID in info.manufacturer_data
                or LIPPERT_MANUFACTURER_ID_ALT in info.manufacturer_data
                or (info.name and info.name.startswith(GATEWAY_NAME_PREFIX))
                or X180T_DISCOVERY_SERVICE_UUID in {
                    uuid.lower() for uuid in info.service_uuids
                }
            ):
                devices[info.address] = info.name or info.address

        if not devices:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(devices)}
            ),
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: "ConfigEntry",
    ) -> OptionsFlow:
        """Return the options flow for this handler."""
        return OneControlOptionsFlow()

    # ------------------------------------------------------------------
    # Reconfigure an existing entry (change pairing method / PIN in place)
    # ------------------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-ask the pairing method and PIN for an already-configured gateway.

        Lets a user correct a mislabeled gateway (e.g. a PIN gateway that was
        onboarded as push-to-pair) without deleting and re-adding it.  Reuses the
        pairing-method → confirm steps; the difference is the final action
        updates and reloads the existing entry instead of creating a new one.
        """
        entry = self._get_reconfigure_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.title
        self._gateway_family = entry.data.get(
            CONF_GATEWAY_FAMILY, GATEWAY_FAMILY_LEGACY
        )
        self._advertised_gateway_version = entry.data.get(
            CONF_ADVERTISED_GATEWAY_VERSION
        )
        self._current_gateway_pin = entry.data.get(CONF_GATEWAY_PIN)
        self._current_bt_pin = entry.data.get(CONF_BLUETOOTH_PIN, "")
        try:
            # Pre-select the gateway's currently-stored method in the form.
            self._pairing_method = PairingMethod(
                entry.data.get(CONF_PAIRING_METHOD, PairingMethod.UNKNOWN.value)
            )
        except ValueError:
            self._pairing_method = PairingMethod.UNKNOWN

        return await self.async_step_pairing_method()

    # ------------------------------------------------------------------
    # Pairing method selection
    # ------------------------------------------------------------------

    async def async_step_pairing_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user whether their gateway uses Push-to-Pair or PIN."""
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = user_input[CONF_PAIRING_METHOD]
            if chosen == _PAIRING_METHOD_UNSET:
                errors[CONF_PAIRING_METHOD] = "select_pairing_method"
            else:
                self._pairing_method = PairingMethod(chosen)
                return await self.async_step_confirm()

        # Pre-select a method ONLY when the advertisement told us authoritatively
        # (modern TLV BleCapability → PIN or PUSH_BUTTON).  Legacy gateways arrive
        # as UNKNOWN and the advertisement cannot distinguish PIN from push-to-pair,
        # so force an explicit choice rather than letting the form default to its
        # first option (which silently mislabeled PIN gateways as push-to-pair).
        options: dict[str, str] = {
            PairingMethod.PIN.value: "PIN/passkey pairing (6-digit Bluetooth PIN)",
            PairingMethod.PUSH_BUTTON.value: "Push-to-Pair (has a physical Connect button)",
        }
        if self._pairing_method in (PairingMethod.PIN, PairingMethod.PUSH_BUTTON):
            method_key: Any = vol.Required(
                CONF_PAIRING_METHOD, default=self._pairing_method.value
            )
        else:
            options = {
                _PAIRING_METHOD_UNSET: "— Select your gateway's pairing method —",
                **options,
            }
            method_key = vol.Required(
                CONF_PAIRING_METHOD, default=_PAIRING_METHOD_UNSET
            )

        return self.async_show_form(
            step_id="pairing_method",
            data_schema=vol.Schema({method_key: vol.In(options)}),
            errors=errors,
            description_placeholders={"name": self._name or "OneControl"},
        )

    # ------------------------------------------------------------------
    # Confirm & collect PIN
    # ------------------------------------------------------------------

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user for the gateway PIN and create the config entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if self._gateway_family == GATEWAY_FAMILY_X180T:
                pin = ""
            else:
                pin = user_input.get(CONF_GATEWAY_PIN, DEFAULT_GATEWAY_PIN)
            bt_pin = user_input.get(CONF_BLUETOOTH_PIN, "")

            if self._gateway_family == GATEWAY_FAMILY_X180T:
                if self._pairing_method == PairingMethod.PIN and (
                    not bt_pin or len(bt_pin) != 6 or not bt_pin.isdigit()
                ):
                    errors[CONF_BLUETOOTH_PIN] = "invalid_pin"
                elif bt_pin and (len(bt_pin) != 6 or not bt_pin.isdigit()):
                    errors[CONF_BLUETOOTH_PIN] = "invalid_pin"
            elif not pin or len(pin) != 6 or not pin.isdigit():
                errors[CONF_GATEWAY_PIN] = "invalid_pin"
            elif bt_pin and (len(bt_pin) != 6 or not bt_pin.isdigit()):
                errors[CONF_BLUETOOTH_PIN] = "invalid_pin"

            if not errors:
                # Reconfigure: update the changed fields on the existing entry,
                # preserving everything else, then reload.
                if self.source == SOURCE_RECONFIGURE:
                    entry = self._get_reconfigure_entry()
                    new_data = {**entry.data}
                    new_data[CONF_GATEWAY_PIN] = pin
                    new_data[CONF_PAIRING_METHOD] = self._pairing_method.value
                    if bt_pin:
                        new_data[CONF_BLUETOOTH_PIN] = bt_pin
                    else:
                        new_data.pop(CONF_BLUETOOTH_PIN, None)
                    return self.async_update_reload_and_abort(entry, data=new_data)

                data = {
                    CONF_ADDRESS: self._address,
                    CONF_GATEWAY_PIN: pin,
                    CONF_PAIRING_METHOD: self._pairing_method.value,
                    CONF_GATEWAY_FAMILY: self._gateway_family,
                }
                if bt_pin:
                    data[CONF_BLUETOOTH_PIN] = bt_pin
                if self._advertised_gateway_version:
                    data[CONF_ADVERTISED_GATEWAY_VERSION] = (
                        self._advertised_gateway_version
                    )

                return self.async_create_entry(
                    title=self._name or "OneControl",
                    data=data,
                )

        # Build the form — always ask for gateway PIN; show BT PIN field
        # only for PIN-based gateways.  When reconfiguring, pre-fill the values
        # already stored on the entry.
        gateway_pin_default = self._current_gateway_pin or DEFAULT_GATEWAY_PIN
        fields: dict[Any, Any] = {
            vol.Required(CONF_GATEWAY_PIN, default=gateway_pin_default): str,
        }

        # For PIN gateways, show a separate step with extra context
        step_id = "confirm"
        if self._gateway_family == GATEWAY_FAMILY_X180T:
            fields = {}
            if self._pairing_method == PairingMethod.PIN:
                fields[
                    vol.Required(CONF_BLUETOOTH_PIN, default=self._current_bt_pin)
                ] = str
            step_id = "confirm_x180t"
        elif self._pairing_method == PairingMethod.PIN:
            fields[
                vol.Optional(CONF_BLUETOOTH_PIN, default=self._current_bt_pin)
            ] = str
            step_id = "confirm_pin"

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"name": self._name or "OneControl"},
        )

    async def async_step_confirm_pin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the PIN-gateway confirmation step (delegates to confirm)."""
        return await self.async_step_confirm(user_input)

    async def async_step_confirm_x180t(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the X180T confirmation step (delegates to confirm)."""
        return await self.async_step_confirm(user_input)


class OneControlOptionsFlow(OptionsFlow):
    """Handle options for an existing OneControl entry.

    Cover (awning/slide) motor control is opt-in and off by default, as two
    separate tick boxes: **timed** open/close (standard cover controls run the
    motor for a travel time) and **hold-to-run** (``ha_onecontrol.hold_cover``).
    The travel times live on their own "timing" page, shown only when timed
    control is on, and keep two notions distinct:

    * the **fallback travel time** (``cover_safety_timeout``) — how long one
      open/close press runs the motor when a cover has no override, and
    * **per-cover overrides** (``cover_travel``) — optional, per-direction,
      keyed by the "tt:dd" cover key.

    The actual failsafe ceiling is derived from the travel time (see the
    coordinator) and never entered by hand.

    Per-cover overrides are collected one cover per form page with a fixed pair
    of field names (``extend`` / ``retract``), so each field has a translatable
    label and the page can name the cover it edits.  The user only walks those
    pages when they tick the box on the first page, so changing the fallback
    does not mean stepping through every cover.

    Climate zones work the same way: a tick box on the first page walks one
    page per discovered HVAC zone, where the zone's allowed modes and setpoint
    range can be narrowed and its heat sources declared (``climate_zones``,
    see ``climate_zones.py``).  A zone left at the defaults stores nothing.
    """

    def _coordinator(self) -> Any:
        """Return the live coordinator for this entry, if one exists."""
        entries = self.hass.data.get(DOMAIN, {}) if self.hass else {}
        return entries.get(self.config_entry.entry_id)

    def _discovered_covers(self) -> list[tuple[str, str]]:
        """Return discovered covers as (key, friendly name), sorted by key.

        Covers are only enumerable while the gateway is connected, so this may
        be empty mid-setup; the per-cover step is simply skipped in that case.
        """
        coordinator = self._coordinator()
        if coordinator is None:
            return []
        out: list[tuple[str, str]] = []
        for key in sorted(coordinator.covers):
            try:
                table_s, device_s = key.split(":")
                table_id, device_id = int(table_s, 16), int(device_s, 16)
            except ValueError:
                continue
            out.append((key, coordinator.device_name(table_id, device_id)))
        return out

    def _existing_overrides(self) -> dict[str, dict[str, float]]:
        """Return the stored per-cover overrides, defensively copied.

        Copied rather than referenced: the flow mutates this dict as it walks
        the covers, and it must never write through to the entry's options
        before the user submits the last page.
        """
        raw = self.config_entry.options.get(CONF_COVER_TRAVEL)
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, float]] = {}
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, dict):
                out[key] = dict(value)
        return out

    def _discovered_zones(self) -> list[tuple[str, str]]:
        """Return discovered HVAC zones as (settings key, friendly name).

        The settings key is the zone's identity token, so stored settings
        follow the zone through a table renumbering; installs that key
        entities by address use the "tt:dd" key.  A zone whose identity is not
        known yet is left out — it has no entity to configure either.
        """
        coordinator = self._coordinator()
        if coordinator is None:
            return []
        out: list[tuple[str, str]] = []
        for key in sorted(coordinator.hvac_zones):
            try:
                table_s, device_s = key.split(":")
                table_id, device_id = int(table_s, 16), int(device_s, 16)
            except ValueError:
                continue
            zone_id = coordinator.entity_identity(table_id, device_id)
            if zone_id is None:
                if coordinator.identity_mode != "legacy":
                    continue
                zone_id = key
            out.append((zone_id, coordinator.device_name(table_id, device_id)))
        return sorted(out, key=lambda zone: zone[1])

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options: the two cover control paths, climate zones."""
        current = self.config_entry.options
        timed, hold = cover_control_modes(current)

        if user_input is not None:
            self._enable_timed = bool(user_input[CONF_ENABLE_TIMED_COVER_CONTROL])
            self._enable_hold = bool(user_input[CONF_ENABLE_HOLD_COVER_CONTROL])
            # Kept unless the timing page changes it, so turning timed control
            # off and on again doesn't lose the travel times.
            self._fallback_travel = float(
                current.get(CONF_COVER_SAFETY_TIMEOUT, DEFAULT_COVER_SAFETY_TIMEOUT)
            )
            # Start from the stored overrides so covers the user does not walk
            # through (or that are offline right now) keep their values.
            self._travel_merged = self._existing_overrides()
            self._travel_covers = []
            self._travel_index = 0
            # Same for climate zones: start from what is stored, walk only
            # the zones the gateway has discovered, and only when asked to.
            self._zones_merged = stored_zone_overrides(current)
            self._zone_pages = (
                self._discovered_zones()
                if user_input.get(CONF_CONFIGURE_CLIMATE_ZONES)
                else []
            )
            self._zone_index = 0
            if self._enable_timed:
                return await self.async_step_timing()
            return await self._after_travel()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ENABLE_TIMED_COVER_CONTROL, default=timed): bool,
                    vol.Required(CONF_ENABLE_HOLD_COVER_CONTROL, default=hold): bool,
                    vol.Required(CONF_CONFIGURE_CLIMATE_ZONES, default=False): bool,
                }
            ),
        )

    async def async_step_timing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Timing control: the fallback travel time and per-cover travel times."""
        current = self.config_entry.options
        if user_input is not None:
            self._fallback_travel = float(user_input[CONF_COVER_SAFETY_TIMEOUT])
            self._travel_covers = (
                self._discovered_covers()
                if user_input.get(CONF_CONFIGURE_COVER_TRAVEL)
                else []
            )
            self._travel_index = 0
            if self._travel_covers:
                return await self.async_step_travel()
            return await self._after_travel()

        return self.async_show_form(
            step_id="timing",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_COVER_SAFETY_TIMEOUT,
                        default=current.get(
                            CONF_COVER_SAFETY_TIMEOUT, DEFAULT_COVER_SAFETY_TIMEOUT
                        ),
                    ): vol.All(vol.Coerce(float), vol.Range(min=1.0, max=60.0)),
                    vol.Required(
                        CONF_CONFIGURE_COVER_TRAVEL,
                        default=bool(current.get(CONF_COVER_TRAVEL)),
                    ): bool,
                }
            ),
        )

    async def async_step_travel(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect one cover's optional per-direction travel times."""
        covers = self._travel_covers
        index = self._travel_index
        cover_key, cover_name = covers[index]

        if user_input is not None:
            override: dict[str, float] = {}
            extend = _as_travel_seconds(user_input.get(CONF_COVER_TRAVEL_EXTEND))
            retract = _as_travel_seconds(user_input.get(CONF_COVER_TRAVEL_RETRACT))
            if extend is not None:
                override["extend"] = extend
            if retract is not None:
                override["retract"] = retract
            if override:
                self._travel_merged[cover_key] = override
            else:
                # Both blank: drop the override so the fallback applies again.
                self._travel_merged.pop(cover_key, None)
            self._travel_index = index + 1
            if self._travel_index < len(covers):
                return await self.async_step_travel()
            return await self._after_travel()

        previous = self._existing_overrides().get(cover_key, {})
        fields: dict[Any, Any] = {}
        for key, direction in (
            (CONF_COVER_TRAVEL_EXTEND, "extend"),
            (CONF_COVER_TRAVEL_RETRACT, "retract"),
        ):
            seconds = _as_travel_seconds(previous.get(direction))
            if seconds is None:
                fields[vol.Optional(key)] = _COVER_TRAVEL_FIELD
            else:
                # Pre-fill via ``suggested_value``, not ``default``: a default
                # is applied when the frontend leaves the key out (which it
                # does when the user empties the field), so a stored override
                # could never be cleared.
                fields[
                    vol.Optional(key, description={"suggested_value": seconds})
                ] = _COVER_TRAVEL_FIELD

        return self.async_show_form(
            step_id="travel",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "name": cover_name,
                "index": str(index + 1),
                "total": str(len(covers)),
            },
        )

    async def _after_travel(self) -> ConfigFlowResult:
        """Continue with the climate zone pages, or finish."""
        if self._zone_index < len(self._zone_pages):
            return await self.async_step_climate_zone()
        return self._create_options()

    async def async_step_climate_zone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect one climate zone's modes, setpoint range and heat sources."""
        zones = self._zone_pages
        index = self._zone_index
        zone_id, zone_name = zones[index]
        errors: dict[str, str] = {}

        # What the form shows: the stored settings, or — when re-shown after
        # an error — what the user just entered.
        shown = zone_settings({CONF_CLIMATE_ZONES: self._zones_merged}, zone_id)

        if user_input is not None:
            entered = ZoneSettings(
                modes=tuple(
                    mode for field, mode in _ZONE_MODE_FIELDS if user_input.get(field)
                ),
                min_temp=int(user_input[CONF_ZONE_MIN_TEMP]),
                max_temp=int(user_input[CONF_ZONE_MAX_TEMP]),
                heat_sources=tuple(
                    source
                    for field, source in _ZONE_HEAT_SOURCE_FIELDS
                    if user_input.get(field)
                ),
            )
            if entered.min_temp >= entered.max_temp:
                errors["base"] = "zone_min_not_below_max"
                shown = entered
            else:
                override = zone_override(entered)
                if override is None:
                    # Back at the defaults: store nothing for this zone.
                    self._zones_merged.pop(zone_id, None)
                else:
                    self._zones_merged[zone_id] = override
                self._zone_index = index + 1
                return await self._after_travel()

        fields: dict[Any, Any] = {
            vol.Required(field, default=mode in shown.modes): bool
            for field, mode in _ZONE_MODE_FIELDS
        }
        fields[vol.Required(CONF_ZONE_MIN_TEMP, default=shown.min_temp)] = _ZONE_TEMP_FIELD
        fields[vol.Required(CONF_ZONE_MAX_TEMP, default=shown.max_temp)] = _ZONE_TEMP_FIELD
        for field, source in _ZONE_HEAT_SOURCE_FIELDS:
            fields[vol.Required(field, default=source in shown.heat_sources)] = bool

        return self.async_show_form(
            step_id="climate_zone",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "name": zone_name,
                "index": str(index + 1),
                "total": str(len(zones)),
            },
        )

    def _create_options(self) -> ConfigFlowResult:
        """Build and persist the options entry.

        Merges onto the existing options so unrelated keys (e.g. the bonded
        BLE source the coordinator persists there) survive a save of this form.
        """
        options = {
            **self.config_entry.options,
            CONF_ENABLE_TIMED_COVER_CONTROL: self._enable_timed,
            CONF_ENABLE_HOLD_COVER_CONTROL: self._enable_hold,
            CONF_COVER_SAFETY_TIMEOUT: self._fallback_travel,
        }
        # The single pre-1.0.62 switch is replaced by the two above.
        options.pop(CONF_ENABLE_COVER_CONTROL, None)
        if self._travel_merged:
            options[CONF_COVER_TRAVEL] = self._travel_merged
        else:
            options.pop(CONF_COVER_TRAVEL, None)
        if self._zones_merged:
            options[CONF_CLIMATE_ZONES] = self._zones_merged
        else:
            options.pop(CONF_CLIMATE_ZONES, None)
        return self.async_create_entry(data=options)
