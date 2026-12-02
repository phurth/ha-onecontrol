"""OneControl BLE integration for Home Assistant."""

from __future__ import annotations

import logging
import re

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration

from .const import (
    CONF_BLUETOOTH_PIN,
    CONF_BONDED_SOURCE,
    CONF_CLIMATE_ZONES,
    CONF_ENABLE_COVER_CONTROL,
    CONF_GATEWAY_FAMILY,
    CONF_PAIRING_METHOD,
    GATEWAY_FAMILY_X180T,
    DOMAIN,
)
from .ble_agent import async_get_bonded_adapter_macs, remove_bond
from .card import async_register_cover_card
from .coordinator import OneControlCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = [
    "binary_sensor",
    "button",
    "climate",
    "light",
    "sensor",
    "switch",
]

# Cover (motor control) is opt-in: awnings/slides use H-bridge motors with no
# limit switches or supervision, so exposing open/close is disabled by default
# and enabled only through the options flow after the user accepts a disclaimer.
_OPTIONAL_PLATFORMS: tuple[str, ...] = ("cover",)


def _enabled_platforms(entry: ConfigEntry) -> list[str]:
    """Return the platforms to forward for *entry*, honouring cover opt-in."""
    platforms = list(PLATFORMS)
    if entry.options.get(CONF_ENABLE_COVER_CONTROL):
        platforms.extend(_OPTIONAL_PLATFORMS)
    return platforms


def _reload_snapshot(entry: ConfigEntry) -> tuple[dict, dict]:
    """Return the parts of *entry* whose change requires a reload.

    CONF_BONDED_SOURCE is runtime state: the coordinator writes it after it
    authenticates and reads it on every connect, so it needs no reload.
    Reloading for it tore the entry down seconds after the first connect,
    while the old coordinator was still discovering devices (issue #16).

    CONF_CLIMATE_ZONES is read live by the climate entities, so a change only
    needs their state refreshed (see _async_update_listener).
    """
    options = {
        k: v
        for k, v in entry.options.items()
        if k not in (CONF_BONDED_SOURCE, CONF_CLIMATE_ZONES)
    }
    return dict(entry.data), options


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its data or user options change."""
    key = (entry.entry_id, "reload_snapshot")
    snapshot = _reload_snapshot(entry)
    if hass.data[DOMAIN].get(key) == snapshot:
        # Nothing that needs a reconnect changed.  Per-zone climate settings
        # are read live by the climate entities, so refreshing their state is
        # enough — a reload would drop the gateway connection for nothing.
        coordinator = hass.data[DOMAIN].get(entry.entry_id)
        if coordinator is not None:
            coordinator.async_update_listeners()
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entry to new version."""
    _LOGGER.info(
        "Migrating OneControl entry %s from version %s",
        entry.entry_id,
        entry.version,
    )

    version = entry.version

    if version == 1:
        # v1→v2: drop table_id from device entity unique_ids.
        # Old format: {mac12hex}_{type}_{table:02x}{device:02x}
        # New format: {mac12hex}_{type}_{device:02x}
        _DEVICE_TYPES = (
            "switch", "gen_switch", "light", "rgb", "climate", "cover",
            "gen_quiet", "tank", "generator", "gen_battery", "gen_temp",
            "hourmeter",
        )
        pattern = re.compile(
            r"^([0-9a-f]{12})_("
            + "|".join(re.escape(t) for t in _DEVICE_TYPES)
            + r")_([0-9a-f]{2})([0-9a-f]{2})$"
        )

        ent_reg = er.async_get(hass)
        entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)

        # Group old-format entries by their normalized (target) unique_id
        normalized: dict[str, list[er.RegistryEntry]] = {}
        for ent in entries:
            m = pattern.match(ent.unique_id or "")
            if m:
                mac, etype, _table, device = m.groups()
                norm_id = f"{mac}_{etype}_{device}"
                normalized.setdefault(norm_id, []).append(ent)

        for norm_id, ents in normalized.items():
            if len(ents) == 1:
                ent_reg.async_update_entity(ents[0].entity_id, new_unique_id=norm_id)
                _LOGGER.debug("Migration: renamed %s → %s", ents[0].unique_id, norm_id)
            else:
                # Multiple entries for the same logical device (e.g. table_id drifted).
                # Keep the most recently modified; remove the rest.
                ents_sorted = sorted(
                    ents,
                    key=lambda e: getattr(e, "modified_at", None) or 0,
                    reverse=True,
                )
                survivor = ents_sorted[0]
                for stale in ents_sorted[1:]:
                    ent_reg.async_remove(stale.entity_id)
                    _LOGGER.info(
                        "Migration: removed duplicate entity %s (unique_id=%s)",
                        stale.entity_id,
                        stale.unique_id,
                    )
                ent_reg.async_update_entity(survivor.entity_id, new_unique_id=norm_id)
                _LOGGER.info(
                    "Migration: renamed survivor %s → %s", survivor.unique_id, norm_id
                )

        hass.config_entries.async_update_entry(entry, version=2)
        _LOGGER.info(
            "Migration of OneControl entry %s to version 2 complete", entry.entry_id
        )
        version = 2

    if version == 2:
        if (
            entry.data.get(CONF_GATEWAY_FAMILY) == GATEWAY_FAMILY_X180T
            and entry.data.get(CONF_PAIRING_METHOD) != "pin"
            and CONF_BLUETOOTH_PIN in entry.data
        ):
            new_data = {
                key: value
                for key, value in entry.data.items()
                if key != CONF_BLUETOOTH_PIN
            }
            hass.config_entries.async_update_entry(
                entry,
                data=new_data,
                version=3,
            )
            _LOGGER.info(
                "Migrated X180T push-button entry %s by removing stale bluetooth_pin",
                entry.entry_id,
            )
            version = 3
        else:
            hass.config_entries.async_update_entry(entry, version=3)
            _LOGGER.info(
                "Migration of OneControl entry %s to version 3 complete", entry.entry_id
            )
            version = 3

    if version == 3:
        hass.config_entries.async_update_entry(entry, version=4)
        _LOGGER.info(
            "Migration of OneControl entry %s to version 4 complete", entry.entry_id
        )
        version = 4

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up OneControl from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    existing: OneControlCoordinator | None = hass.data[DOMAIN].get(entry.entry_id)
    if existing is not None:
        _LOGGER.warning(
            "Stale OneControl coordinator detected for entry %s (instance=%s) — disconnecting before setup",
            entry.entry_id,
            getattr(existing, "instance_tag", "unknown"),
        )
        try:
            await existing.async_disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed disconnecting stale OneControl coordinator")

    coordinator = OneControlCoordinator(hass, entry)

    # Compute the platform list once and stash it alongside the coordinator so
    # unload can tear down exactly what was forwarded (recomputing on unload
    # would read the *new* options after a cover-control toggle and leave the
    # cover platform loaded).
    platforms = _enabled_platforms(entry)

    # Store coordinator for platform setup
    hass.data[DOMAIN][entry.entry_id] = coordinator
    hass.data[DOMAIN][(entry.entry_id, "platforms")] = platforms
    hass.data[DOMAIN][(entry.entry_id, "reload_snapshot")] = _reload_snapshot(entry)
    _LOGGER.info(
        "Initialized OneControl coordinator for entry %s (instance=%s)",
        entry.entry_id,
        coordinator.instance_tag,
    )

    # Reload when options change so toggling cover control takes effect.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # The hold-to-run dashboard card is only useful with cover control on.
    if "cover" in platforms:
        try:
            integration = await async_get_integration(hass, DOMAIN)
            await async_register_cover_card(hass, str(integration.version))
        except Exception:  # noqa: BLE001 - never block setup on the card
            _LOGGER.exception("Could not register the awning/slide card")

    # Home Assistant does not unload entries on shutdown.  Close the coordinator
    # explicitly, otherwise the Bluetooth stack going down looks like a dropped
    # link and the reconnect ladder keeps running against it, delaying the stop.
    async def _async_close_on_stop(event: Event) -> None:
        await coordinator.async_disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_close_on_stop)
    )

    # Connect in a background task so bootstrap completion isn't blocked.  Tie it
    # to the entry (not the global loop) so Home Assistant cancels it on unload —
    # otherwise an in-flight connect ladder could outlive the entry and keep
    # driving the adapter after a reload.
    entry.async_create_background_task(
        hass,
        coordinator.async_connect(),
        "ha_onecontrol_initial_connect",
    )

    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    platforms = hass.data[DOMAIN].get((entry.entry_id, "platforms"), PLATFORMS)

    # Close the coordinator before its platforms go.  A live coordinator keeps
    # dispatching gateway frames while the platforms unload, and the discovery
    # callbacks then add entities through platforms that are already gone.
    # Those orphans keep the unique IDs, so the next setup's entities are
    # rejected as duplicates and the orphans sit "unavailable" (issue #16).
    coordinator: OneControlCoordinator | None = hass.data[DOMAIN].get(entry.entry_id)
    if coordinator is not None:
        _LOGGER.info(
            "Unloading OneControl coordinator for entry %s (instance=%s)",
            entry.entry_id,
            coordinator.instance_tag,
        )
        try:
            await coordinator.async_disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed disconnecting OneControl coordinator on unload")

    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data[DOMAIN].pop((entry.entry_id, "platforms"), None)
        hass.data[DOMAIN].pop((entry.entry_id, "reload_snapshot"), None)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the gateway's BlueZ bond when its entry is deleted.

    A bond that has authenticated before is never removed automatically, so
    deleting and re-adding the gateway is how a user forces a fresh pairing
    (after a gateway reset or replacement).
    """
    address = entry.data.get(CONF_ADDRESS)
    if not address:
        return
    for adapter_mac in await async_get_bonded_adapter_macs(address):
        await remove_bond(address, adapter_mac)
