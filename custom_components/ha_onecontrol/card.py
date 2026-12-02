"""Serve the awning/slide dashboard card (frontend/onecontrol-cover-card.js).

The card ships with the integration: when an entry has cover control enabled,
the JavaScript is served from ``/ha_onecontrol/onecontrol-cover-card.js`` and
added to the frontend, so it appears in the dashboard card picker as
"OneControl awning/slide". Card and ``ha_onecontrol.hold_cover`` are always the
same version. Registered once per Home Assistant run.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_FILENAME = "onecontrol-cover-card.js"
CARD_URL = f"/{DOMAIN}/{CARD_FILENAME}"
CARD_PATH = Path(__file__).parent / "frontend" / CARD_FILENAME
_REGISTERED_KEY = f"{DOMAIN}_cover_card_registered"


async def async_register_cover_card(hass, version: str | None) -> None:
    """Serve the card and load it in the frontend (idempotent)."""
    if hass.data.get(_REGISTERED_KEY):
        return
    if getattr(hass, "http", None) is None:
        _LOGGER.debug("HTTP not available; not registering the cover card")
        return
    from homeassistant.components.frontend import add_extra_js_url  # noqa: PLC0415
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), False)]
    )
    # The version query makes browsers fetch the new card after an update.
    add_extra_js_url(hass, f"{CARD_URL}?v={version or '0'}")
    hass.data[_REGISTERED_KEY] = True
    _LOGGER.debug("Registered the awning/slide card at %s", CARD_URL)
