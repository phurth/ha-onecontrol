"""Behaviour of the awning/slide dashboard card in a real browser.

Loads custom_components/ha_onecontrol/frontend/onecontrol-cover-card.js into
headless Chromium with a fake ``hass`` and drives real pointer events.
Skipped where Playwright isn't installed (e.g. the normal test run).
"""

from __future__ import annotations

from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")

CARD = Path(__file__).resolve().parents[1] / "custom_components" / "ha_onecontrol" / "frontend" / "onecontrol-cover-card.js"

HARNESS = """
window.calls = [];
window.releases = [];
window.t0 = performance.now();
window.makeHass = (opts = {}) => ({
  states: {"cover.awning": {entity_id: "cover.awning", state: opts.state || "unknown",
           attributes: {friendly_name: "Awning", table_id: 0, raw_status: "0xC0"}}},
  services: opts.noService ? {} : {ha_onecontrol: {hold_cover: {}}},
  callService: (d, s, data, target) => {
    calls.push({t: performance.now() - t0, svc: d + "." + s, data, target});
    return opts.fail ? Promise.reject(new Error("boom")) : Promise.resolve();
  },
});
window.mount = (config, hassOpts) => {
  document.body.innerHTML = "";
  const c = document.createElement("onecontrol-cover-card");
  c.setConfig(config);
  c.hass = makeHass(hassOpts);
  c.addEventListener("onecontrol-release", (e) => releases.push(e.detail));
  document.body.appendChild(c);
  window.card = c;
  window.calls.length = 0;
  window.releases.length = 0;
  window.t0 = performance.now();
};
window.btn = (sel) => card.shadowRoot.querySelector(sel);
window.down = (sel, type = "mouse") => btn(sel).dispatchEvent(new PointerEvent("pointerdown", {pointerType: type, button: 0, bubbles: true}));
window.up = (sel, ev = "pointerup") => btn(sel).dispatchEvent(new PointerEvent(ev, {bubbles: true}));
"""


@pytest.fixture(scope="module")
def page():
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.set_content("<html><body></body></html>")
        pg.add_script_tag(path=str(CARD))
        pg.add_script_tag(content=HARNESS)
        yield pg
        browser.close()


def _calls(page):
    return page.evaluate("calls")


def test_hold_calls_immediately_and_repeats_then_stops(page) -> None:
    page.evaluate("mount({entity: 'cover.awning', window: 1.0, interval: 300})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(1000)
    page.evaluate("up('button[data-direction=open]')")
    page.wait_for_timeout(100)
    calls = _calls(page)
    holds = [c for c in calls if c["svc"] == "ha_onecontrol.hold_cover"]
    assert holds[0]["t"] < 50, "first call should be immediate"
    assert 3 <= len(holds) <= 5, holds
    assert all(c["data"] == {"direction": "open", "window": 1.0} for c in holds)
    assert all(c["target"] == {"entity_id": "cover.awning"} for c in calls)
    assert calls[-1]["svc"] == "cover.stop_cover"
    assert sum(c["svc"] == "cover.stop_cover" for c in calls) == 1
    page.wait_for_timeout(500)
    assert len(_calls(page)) == len(calls), "calls continued after release"


def test_pointer_cancel_releases(page) -> None:
    page.evaluate("mount({entity: 'cover.awning'})")
    page.evaluate("down('button[data-direction=close]', 'touch')")
    page.wait_for_timeout(400)
    page.evaluate("up('button[data-direction=close]', 'pointercancel')")
    page.wait_for_timeout(400)
    calls = _calls(page)
    assert calls[-1]["svc"] == "cover.stop_cover"
    assert {c["data"].get("direction") for c in calls if c["svc"].endswith("hold_cover")} == {"close"}
    assert page.evaluate("releases")[0]["reason"] == "pointercancel"


def test_tap_shorter_than_hold_delay_does_nothing(page) -> None:
    page.evaluate("mount({entity: 'cover.awning', hold_delay: 600})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(300)
    page.evaluate("up('button[data-direction=open]')")
    page.wait_for_timeout(600)
    assert _calls(page) == []


def test_max_hold_caps_the_run(page) -> None:
    page.evaluate("mount({entity: 'cover.awning', max_hold: 1, interval: 200, window: 1})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(1600)
    calls = _calls(page)
    stop = [c for c in calls if c["svc"] == "cover.stop_cover"]
    assert len(stop) == 1 and 900 <= stop[0]["t"] <= 1300, stop
    assert all(c["t"] <= stop[0]["t"] for c in calls if c["svc"].endswith("hold_cover"))
    page.evaluate("up('button[data-direction=open]')")


def test_page_hidden_releases(page) -> None:
    page.evaluate("mount({entity: 'cover.awning'})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(300)
    page.evaluate("""
      Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true});
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', {value: 'visible', configurable: true});
    """)
    page.wait_for_timeout(400)
    calls = _calls(page)
    assert calls[-1]["svc"] == "cover.stop_cover"
    assert page.evaluate("releases")[0]["reason"] == "page hidden"


def test_disabled_without_cover_control(page) -> None:
    page.evaluate("mount({entity: 'cover.awning'}, {noService: true})")
    assert page.evaluate("[...card.shadowRoot.querySelectorAll('button')].every(b => b.disabled)")
    assert "Turn on cover control" in page.evaluate("card.shadowRoot.querySelector('.hint').textContent")


def test_stop_button(page) -> None:
    page.evaluate("mount({entity: 'cover.awning'})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(200)
    page.evaluate("btn('button.stop').click()")
    page.wait_for_timeout(500)
    calls = _calls(page)
    assert [c["svc"] for c in calls].count("cover.stop_cover") == 1
    assert calls[-1]["svc"] == "cover.stop_cover"


def test_show_stop_false_hides_stop(page) -> None:
    page.evaluate("mount({entity: 'cover.awning', show_stop: false})")
    assert page.evaluate("btn('button.stop')") is None
    assert page.evaluate("btn('.row').classList.contains('no-stop')")
    page.evaluate("down('button[data-direction=close]')")
    page.wait_for_timeout(100)
    page.evaluate("up('button[data-direction=close]')")
    page.wait_for_timeout(100)
    svcs = [c["svc"] for c in _calls(page)]
    assert svcs[0] == "ha_onecontrol.hold_cover"
    assert svcs[-1] == "cover.stop_cover"
    page.evaluate("mount({entity: 'cover.awning'})")
    assert page.evaluate("btn('button.stop')") is not None


def test_failed_call_stops_repeating(page) -> None:
    page.evaluate("mount({entity: 'cover.awning', interval: 200}, {fail: true})")
    page.evaluate("down('button[data-direction=open]')")
    page.wait_for_timeout(700)
    calls = _calls(page)
    assert len([c for c in calls if c["svc"].endswith("hold_cover")]) == 1
    assert "failed" in page.evaluate("card.shadowRoot.querySelector('.error').textContent")
    page.evaluate("up('button[data-direction=open]')")


def test_config_validation(page) -> None:
    err = page.evaluate("""() => { try { document.createElement('onecontrol-cover-card').setConfig({entity: 'light.x'}); return ''; } catch (e) { return e.message; } }""")
    assert "OneControl cover" in err
    # The interval is kept within half the window.
    page.evaluate("mount({entity: 'cover.awning', window: 0.6, interval: 2000})")
    assert page.evaluate("card._config.interval") == 300
