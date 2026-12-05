"""Cover platform for OneControl BLE integration.

Creates Cover entities that show the current state (opening/closing/stopped)
and allow control via open/close/stop commands.

Cover control is opt-in: awnings/slides use H-bridge motors with no limit
switches or supervision, so this platform is only loaded when the user enables
it in the integration options.

Reference: INTERNALS.md § Cover / Slide / Awning
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MetadataCommitted, OneControlCoordinator
from .entity import DeviceEntityAdder, OneControlDeviceEntity
from .protocol.events import CoverStatus

_LOGGER = logging.getLogger(__name__)

SERVICE_HOLD_COVER = "hold_cover"
ATTR_DIRECTION = "direction"
ATTR_WINDOW = "window"
DEFAULT_HOLD_WINDOW_S = 1.0
MIN_HOLD_WINDOW_S = 0.3
MAX_HOLD_WINDOW_S = 5.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up OneControl cover entities from a config entry."""
    coordinator: OneControlCoordinator = hass.data[DOMAIN][entry.entry_id]
    address = entry.data[CONF_ADDRESS]

    adder = DeviceEntityAdder(hass, coordinator, address, async_add_entities, "cover")

    @callback
    def _sweep() -> None:
        """Create entities for covers already known to the coordinator."""
        for cov in list(coordinator.covers.values()):
            adder.offer("cover", cov.table_id, cov.device_id, OneControlCover)

    @callback
    def _on_event(event: Any) -> None:
        if isinstance(event, CoverStatus):
            adder.offer("cover", event.table_id, event.device_id, OneControlCover)
        elif isinstance(event, MetadataCommitted):
            _sweep()

    coordinator.register_event_callback(_on_event)
    _sweep()

    # Hold-to-run, e.g. from the dashboard cards or Home Assistant 2026.12's
    # "Button held" trigger. Only registered when the user turned on
    # hold-to-run cover control.
    if not getattr(coordinator, "cover_hold_enabled", False):
        return
    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_HOLD_COVER,
        {
            vol.Required(ATTR_DIRECTION): vol.In(["open", "close"]),
            vol.Optional(ATTR_WINDOW, default=DEFAULT_HOLD_WINDOW_S): vol.All(
                vol.Coerce(float), vol.Range(min=MIN_HOLD_WINDOW_S, max=MAX_HOLD_WINDOW_S)
            ),
        },
        "async_hold_cover",
    )


class OneControlCover(OneControlDeviceEntity, CoordinatorEntity[OneControlCoordinator], CoverEntity):
    """Cover entity with open/close/stop control.

    Shows opening / closing / stopped state from the H-Bridge status event.
    Position is exposed when available (0xFF means unknown).
    """

    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.AWNING

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Open/close only with timed control on; Stop is always offered."""
        if getattr(self.coordinator, "cover_timed_enabled", False):
            return CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
        return CoverEntityFeature.STOP

    def _require_timed(self) -> None:
        if not getattr(self.coordinator, "cover_timed_enabled", False):
            raise ServiceValidationError(
                "Timed open/close is turned off for this OneControl gateway. Turn on timed cover "
                "control in the integration's options, or use hold-to-run (ha_onecontrol.hold_cover)."
            )

    def __init__(
        self,
        coordinator: OneControlCoordinator,
        address: str,
        table_id: int,
        device_id: int,
    ) -> None:
        super().__init__(coordinator)
        self._bind_device(address, table_id, device_id, "cover", legacy_with_table=True)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            name=f"OneControl {address}",
            manufacturer="Lippert / LCI",
            model="BLE Gateway",
            connections={("bluetooth", address)},
        )
        self._unsub = coordinator.register_event_callback(self._on_event)

    @property
    def name(self) -> str:
        return self.coordinator.device_name(self._table_id, self._device_id)

    @property
    def available(self) -> bool:
        # Cover controls should remain available once the device has been
        # discovered, and while the gateway link is connected.
        return self._oc_resolved and (
            self._key in self.coordinator.covers or self.coordinator.connected
        )

    @property
    def is_closed(self) -> bool | None:
        """Return True if the cover is fully closed.

        Position 0 = fully retracted/closed.
        None returned when position is unknown (0xFF or absent).
        """
        cov = self.coordinator.covers.get(self._key)
        if not cov:
            return None
        # Motor is running — state is transitional
        if cov.ha_state in ("opening", "closing"):
            return False
        # Motor stopped — use position if available
        if cov.position is None or cov.position == 0xFF:
            return None
        return cov.position == 0

    @property
    def is_opening(self) -> bool:
        cov = self.coordinator.covers.get(self._key)
        return cov.ha_state == "opening" if cov else False

    @property
    def is_closing(self) -> bool:
        cov = self.coordinator.covers.get(self._key)
        return cov.ha_state == "closing" if cov else False

    @property
    def current_cover_position(self) -> int | None:
        """Position 0-100, None if unknown."""
        cov = self.coordinator.covers.get(self._key)
        if not cov or cov.position is None or cov.position == 0xFF:
            return None
        return cov.position

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cov = self.coordinator.covers.get(self._key)
        if not cov:
            return {}
        return {
            "raw_status": f"0x{cov.status:02X}",
            "table_id": self._table_id,
            "device_id": self._device_id,
        }

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover (extend motor) for its travel time."""
        self._oc_require_address()
        self._require_timed()
        _LOGGER.info("Cover open requested key=%s table=%d device=0x%02X", self._key, self._table_id, self._device_id)
        await self.coordinator.async_cover(self._table_id, self._device_id, 0x01)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover (retract motor) for its travel time."""
        self._oc_require_address()
        self._require_timed()
        _LOGGER.debug("Cover close key=%s table=%d device=0x%02X", self._key, self._table_id, self._device_id)
        await self.coordinator.async_cover(self._table_id, self._device_id, 0x02)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover motor."""
        self._oc_require_address()
        _LOGGER.debug("Cover stop key=%s table=%d device=0x%02X", self._key, self._table_id, self._device_id)
        await self.coordinator.async_cover(self._table_id, self._device_id, 0x00)

    async def async_hold_cover(self, direction: str, window: float = DEFAULT_HOLD_WINDOW_S) -> None:
        """Move only while this keeps being called, like holding the panel button.

        Each call keeps the motor running for ``window`` seconds; when calls
        stop (button released, or a repeat lost), the cover stops.
        """
        self._oc_require_address()
        if not getattr(self.coordinator, "cover_hold_enabled", False):
            raise ServiceValidationError(
                "Hold-to-run is turned off for this OneControl gateway. Turn on hold-to-run "
                "cover control in the integration's options."
            )
        await self.coordinator.async_cover_hold(
            self._table_id, self._device_id, 0x01 if direction == "open" else 0x02, window
        )

    async def async_will_remove_from_hass(self) -> None:
        self._unsub()

    @callback
    def _on_event(self, event: Any) -> None:
        if (
            isinstance(event, CoverStatus)
            and event.table_id == self._table_id
            and event.device_id == self._device_id
        ):
            self.async_write_ha_state()
