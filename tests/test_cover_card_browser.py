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
    assert "Turn on hold-to-run cover control" in page.evaluate("card.shadowRoot.querySelector('.hint').textContent")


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


# ── Compact button with pop-up ───────────────────────────────────────────

BUTTON_HARNESS = """
window.mountButton = (config, hassOpts) => {
  document.querySelectorAll('.onecontrol-cover-popup').forEach((el) => el.remove());
  document.body.innerHTML = "";
  const b = document.createElement("onecontrol-cover-button");
  b.setConfig(config);
  b.hass = makeHass(hassOpts);
  window.moreInfo = [];
  if (!window.moreInfoListening) {
    window.moreInfoListening = true;
    document.addEventListener("hass-more-info", (e) => moreInfo.push(e.detail.entityId));
  }
  document.body.appendChild(b);
  window.button = b;
  window.calls.length = 0;
};
window.popup = () => document.querySelector('.onecontrol-cover-popup');
window.inner = () => popup().querySelector('onecontrol-cover-card');
window.pbtn = (sel) => inner().shadowRoot.querySelector(sel);
"""


def _button_page(page):
    page.add_script_tag(content=BUTTON_HARNESS)


def test_button_shows_state_and_opens_popup(page) -> None:
    _button_page(page)
    page.evaluate("mountButton({entity: 'cover.awning'}, {state: 'opening'})")
    assert page.evaluate("button.shadowRoot.querySelector('.name').textContent") == "Awning"
    assert page.evaluate("button.shadowRoot.querySelector('.state').textContent") == "Extending"
    assert page.evaluate("popup()") is None
    page.evaluate("button.shadowRoot.querySelector('button.tile').click()")
    assert page.evaluate("!!popup()")
    assert page.evaluate("popup().querySelector('.title').textContent") == "Awning"
    # The controls in the pop-up are the embedded hold-to-run card.
    assert page.evaluate("inner().hasAttribute('embedded')")
    assert page.evaluate("getComputedStyle(inner().shadowRoot.querySelector('.head')).display") == "none"


def test_popup_hold_and_release(page) -> None:
    _button_page(page)
    page.evaluate("mountButton({entity: 'cover.awning', interval: 200})")
    page.evaluate("button.shadowRoot.querySelector('button.tile').click()")
    page.evaluate("pbtn('button[data-direction=close]').dispatchEvent(new PointerEvent('pointerdown', {pointerType: 'touch', button: 0, bubbles: true}))")
    page.wait_for_timeout(500)
    page.evaluate("pbtn('button[data-direction=close]').dispatchEvent(new PointerEvent('pointerup', {bubbles: true}))")
    page.wait_for_timeout(100)
    svcs = [c["svc"] for c in _calls(page)]
    assert svcs.count("ha_onecontrol.hold_cover") >= 2
    assert svcs[-1] == "cover.stop_cover"
    assert all(c["data"].get("direction", "close") == "close" for c in _calls(page) if c["svc"].endswith("hold_cover"))


def test_closing_popup_mid_hold_stops(page) -> None:
    _button_page(page)
    for how in ("popup().querySelector('button.close').click()",
                "document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}))",
                "popup().dispatchEvent(new MouseEvent('click', {bubbles: true}))"):
        page.evaluate("mountButton({entity: 'cover.awning', interval: 200})")
        page.evaluate("button.shadowRoot.querySelector('button.tile').click()")
        page.evaluate("pbtn('button[data-direction=open]').dispatchEvent(new PointerEvent('pointerdown', {pointerType: 'touch', button: 0, bubbles: true}))")
        page.wait_for_timeout(300)
        page.evaluate(how)
        page.wait_for_timeout(400)
        assert page.evaluate("popup()") is None, how
        svcs = [c["svc"] for c in _calls(page)]
        assert svcs[-1] == "cover.stop_cover", how
        assert svcs.count("cover.stop_cover") == 1, how


def test_more_info_link(page) -> None:
    _button_page(page)
    page.evaluate("mountButton({entity: 'cover.awning'})")
    page.evaluate("button.shadowRoot.querySelector('button.tile').click()")
    page.evaluate("popup().querySelector('button.more').click()")
    assert page.evaluate("popup()") is None
    assert page.evaluate("moreInfo") == ["cover.awning"]


def test_button_registered_in_picker(page) -> None:
    types = page.evaluate("window.customCards.map(c => c.type)")
    assert "onecontrol-cover-card" in types and "onecontrol-cover-button" in types
    names = page.evaluate("window.customCards.filter(c => c.type.startsWith('onecontrol')).map(c => c.name)")
    assert all("Cover" in n for n in names)


# ── Tile card feature ───────────────────────────────────────────────────

FEATURE_HARNESS = """
window.mountFeature = (config, opts = {}) => {
  document.body.innerHTML = "";
  const f = document.createElement("onecontrol-hold-controls");
  f.setConfig({type: "custom:onecontrol-hold-controls", ...config});
  f.hass = makeHass(opts);
  if (opts.legacy) f.stateObj = f._hass.states["cover.awning"];
  else f.context = {entity_id: "cover.awning"};
  document.body.appendChild(f);
  window.feature = f;
  window.calls.length = 0;
};
window.fbtn = (sel) => feature.shadowRoot.querySelector('onecontrol-cover-card').shadowRoot.querySelector(sel);
"""


def test_feature_registered_and_supported(page) -> None:
    page.add_script_tag(content=FEATURE_HARNESS)
    entry = page.evaluate("(() => { const e = window.customCardFeatures.find(f => f.type === 'onecontrol-hold-controls'); return {name: e.name, configurable: e.configurable}; })()")
    assert entry == {"name": "OneControl hold-to-run controls", "configurable": False}
    supported = page.evaluate("""(() => {
      const f = window.customCardFeatures.find(f => f.type === 'onecontrol-hold-controls').supported;
      const hass = makeHass();
      const other = {entity_id: 'cover.garage', attributes: {}};
      return [f(hass, {entity_id: 'cover.awning'}), f(hass.states['cover.awning']),
              f({states: {'cover.garage': other}}, {entity_id: 'cover.garage'}), f(other)];
    })()""")
    assert supported == [True, True, False, False]


@pytest.mark.parametrize("legacy", [False, True])
def test_feature_holds_and_releases(page, legacy: bool) -> None:
    page.add_script_tag(content=FEATURE_HARNESS)
    page.evaluate(f"mountFeature({{interval: 200}}, {{legacy: {str(legacy).lower()}}})")
    ctrl = "feature.shadowRoot.querySelector('onecontrol-cover-card')"
    assert page.evaluate(f"{ctrl}.hasAttribute('feature')")
    assert page.evaluate("getComputedStyle(fbtn('.hint')).display") == "none"
    assert page.evaluate("getComputedStyle(fbtn('.head')).display") == "none"
    page.evaluate("fbtn('button[data-direction=open]').dispatchEvent(new PointerEvent('pointerdown', {pointerType: 'touch', button: 0, bubbles: true}))")
    page.wait_for_timeout(500)
    page.evaluate("fbtn('button[data-direction=open]').dispatchEvent(new PointerEvent('pointerup', {bubbles: true}))")
    page.wait_for_timeout(100)
    calls = _calls(page)
    holds = [c for c in calls if c["svc"] == "ha_onecontrol.hold_cover"]
    assert len(holds) >= 2 and all(c["target"] == {"entity_id": "cover.awning"} for c in holds)
    assert calls[-1]["svc"] == "cover.stop_cover"


def test_feature_options_pass_through(page) -> None:
    page.add_script_tag(content=FEATURE_HARNESS)
    page.evaluate("mountFeature({show_stop: false, extend_label: 'Out'})")
    assert page.evaluate("fbtn('button.stop')") is None
    assert page.evaluate("fbtn('button[data-direction=open]').textContent.trim()") == "Out"
