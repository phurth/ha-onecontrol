"""The awning/slide card is served and added to the frontend once."""

from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from custom_components.ha_onecontrol import card


@pytest.fixture
def frontend(monkeypatch):
    added: list[str] = []
    fe = types.ModuleType("homeassistant.components.frontend")
    fe.add_extra_js_url = lambda hass, url, es5=False: added.append(url)
    http = types.ModuleType("homeassistant.components.http")
    http.StaticPathConfig = lambda url, path, cache: (url, path, cache)
    monkeypatch.setitem(sys.modules, "homeassistant.components.frontend", fe)
    monkeypatch.setitem(sys.modules, "homeassistant.components.http", http)
    return added


def _hass(with_http: bool = True):
    registered: list = []

    async def register(paths):
        registered.extend(paths)

    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=register) if with_http else None)
    return hass, registered


def test_card_file_ships_with_the_integration() -> None:
    assert card.CARD_PATH.is_file()
    text = card.CARD_PATH.read_text()
    assert "customElements.define(CARD_TYPE" in text
    assert '"onecontrol-cover-card"' in text
    assert "ha_onecontrol" in text and "hold_cover" in text


def test_registers_once_with_a_versioned_url(frontend) -> None:
    hass, registered = _hass()
    asyncio.run(card.async_register_cover_card(hass, "1.0.62"))
    asyncio.run(card.async_register_cover_card(hass, "1.0.62"))
    assert registered == [("/ha_onecontrol/onecontrol-cover-card.js", str(card.CARD_PATH), False)]
    assert frontend == ["/ha_onecontrol/onecontrol-cover-card.js?v=1.0.62"]


def test_skipped_without_http(frontend) -> None:
    hass, registered = _hass(with_http=False)
    asyncio.run(card.async_register_cover_card(hass, "1.0.62"))
    assert registered == [] and frontend == []
