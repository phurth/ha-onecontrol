/**
 * OneControl awning/slide card — hold to run.
 *
 * Awning and slide motors only run while their panel button is held. This card
 * works the same way: press and hold Extend or Retract and the cover moves;
 * let go and it stops.
 *
 * While a direction button is held, the card calls the integration's
 * `ha_onecontrol.hold_cover` action immediately and then every `interval` ms.
 * Each call keeps the motor running for `window` seconds, so if the calls stop
 * for any reason (app suspended, connection lost) the cover stops on its own.
 * On release the card also sends `cover.stop_cover` for an immediate stop.
 *
 * Releases: finger/mouse up, pointer cancelled, mouse leaving the button, page
 * hidden, window losing focus, or the `max_hold` cap. There is no tap action:
 * a tap on a direction button only moves the cover for that instant.
 *
 * Config:
 *   type: custom:onecontrol-cover-card
 *   entity: cover.awning            (required)
 *   name: Awning                    (optional, default: entity name)
 *   window: 1.0                     (seconds each call keeps the motor running, 0.3-5)
 *   interval: 300                   (ms between calls; at most half the window)
 *   hold_delay: 0                   (ms to hold before the cover starts moving, e.g. 1000 for slides)
 *   max_hold: 30                    (seconds; stops after this even if still held)
 *   extend_label / retract_label    (optional button labels)
 *   show_stop: true                 (false hides the Stop button)
 */

const CARD_TYPE = "onecontrol-cover-card";
const CARD_VERSION = "0.1.2";

const DEFAULTS = {
  window: 1.0,
  interval: 300,
  hold_delay: 0,
  max_hold: 30,
  extend_label: "Extend",
  retract_label: "Retract",
  show_stop: true,
};

const clamp = (value, min, max) => Math.min(max, Math.max(min, value));

class OneControlCoverCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._config = null;
    this._active = null; // { direction, button, started, delayTimer, repeatTimer, capTimer }
    this._error = "";
    this._onVisibility = () => {
      if (document.visibilityState === "hidden") this._release("page hidden");
    };
    this._onBlur = () => this._release("window lost focus");
  }

  // ── Lovelace API ──────────────────────────────────────────────────────

  setConfig(config) {
    if (!config || typeof config.entity !== "string" || !config.entity.startsWith("cover.")) {
      throw new Error("Set 'entity' to a OneControl cover, e.g. cover.awning");
    }
    const merged = { ...DEFAULTS, ...config };
    merged.window = clamp(Number(merged.window) || DEFAULTS.window, 0.3, 5);
    // Repeat well inside the window so one late call doesn't stop the cover.
    merged.interval = clamp(Number(merged.interval) || DEFAULTS.interval, 100, merged.window * 500);
    merged.hold_delay = clamp(Number(merged.hold_delay) || 0, 0, 5000);
    merged.max_hold = clamp(Number(merged.max_hold) || DEFAULTS.max_hold, 1, 120);
    merged.show_stop = merged.show_stop !== false;
    this._release("reconfigured");
    this._config = merged;
    this._build();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  getCardSize() {
    return 2;
  }

  static getStubConfig(hass) {
    const covers = Object.values(hass?.states || {}).filter(
      (s) =>
        s.entity_id.startsWith("cover.") &&
        s.attributes &&
        "table_id" in s.attributes &&
        "raw_status" in s.attributes,
    );
    return { entity: covers.length ? covers[0].entity_id : "cover.awning" };
  }

  static getConfigForm() {
    return {
      schema: [
        { name: "entity", required: true, selector: { entity: { domain: "cover" } } },
        { name: "name", selector: { text: {} } },
        { name: "window", selector: { number: { min: 0.3, max: 5, step: 0.1, mode: "box", unit_of_measurement: "s" } } },
        { name: "interval", selector: { number: { min: 100, max: 2500, step: 50, mode: "box", unit_of_measurement: "ms" } } },
        { name: "hold_delay", selector: { number: { min: 0, max: 5000, step: 100, mode: "box", unit_of_measurement: "ms" } } },
        { name: "max_hold", selector: { number: { min: 1, max: 120, step: 1, mode: "box", unit_of_measurement: "s" } } },
        { name: "show_stop", default: true, selector: { boolean: {} } },
      ],
    };
  }

  connectedCallback() {
    document.addEventListener("visibilitychange", this._onVisibility);
    window.addEventListener("blur", this._onBlur);
  }

  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this._onVisibility);
    window.removeEventListener("blur", this._onBlur);
    this._release("card removed");
  }

  // ── Rendering ─────────────────────────────────────────────────────────

  _build() {
    const c = this._config;
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { padding: 12px 16px 16px; }
        .head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin-bottom: 12px; }
        .name { font-size: 1.1em; font-weight: 500; }
        .state { color: var(--secondary-text-color); font-size: 0.9em; }
        .row { display: grid; grid-template-columns: 1fr auto 1fr; gap: 8px; }
        .row.no-stop { grid-template-columns: 1fr 1fr; }
        button {
          font: inherit; border: none; border-radius: 12px; padding: 18px 8px;
          background: var(--secondary-background-color, #e0e0e0); color: var(--primary-text-color);
          cursor: pointer; touch-action: none; user-select: none; -webkit-user-select: none;
          -webkit-touch-callout: none; -webkit-tap-highlight-color: transparent;
          display: flex; flex-direction: column; align-items: center; gap: 4px;
        }
        button.dir { min-height: 72px; }
        button.stop { padding: 18px 14px; }
        button.active { background: var(--primary-color); color: var(--text-primary-color, #fff); }
        button:disabled { opacity: 0.4; cursor: default; }
        .hint { margin-top: 10px; font-size: 0.85em; color: var(--secondary-text-color); }
        .error { margin-top: 10px; font-size: 0.85em; color: var(--error-color, #db4437); }
        ha-icon { --mdc-icon-size: 28px; }
      </style>
      <ha-card>
        <div class="head"><span class="name"></span><span class="state"></span></div>
        <div class="row${c.show_stop ? "" : " no-stop"}">
          <button class="dir" data-direction="open" aria-label="${c.extend_label}">
            <ha-icon icon="mdi:arrow-expand-horizontal"></ha-icon><span>${c.extend_label}</span>
          </button>
          ${c.show_stop ? '<button class="stop" aria-label="Stop"><ha-icon icon="mdi:stop"></ha-icon><span>Stop</span></button>' : ""}
          <button class="dir" data-direction="close" aria-label="${c.retract_label}">
            <ha-icon icon="mdi:arrow-collapse-horizontal"></ha-icon><span>${c.retract_label}</span>
          </button>
        </div>
        <div class="hint">Press and hold to move. Release to stop.</div>
        <div class="error" hidden></div>
      </ha-card>`;

    for (const button of this.shadowRoot.querySelectorAll("button.dir")) {
      const direction = button.dataset.direction;
      button.addEventListener("pointerdown", (ev) => {
        if (ev.pointerType === "mouse" && ev.button !== 0) return;
        ev.preventDefault();
        this._press(direction, button);
      });
      for (const type of ["pointerup", "pointercancel", "pointerleave", "lostpointercapture"]) {
        button.addEventListener(type, () => this._release(type));
      }
      button.addEventListener("contextmenu", (ev) => ev.preventDefault());
      button.addEventListener("keydown", (ev) => {
        if ((ev.key === " " || ev.key === "Enter") && !ev.repeat) {
          ev.preventDefault();
          this._press(direction, button);
        }
      });
      button.addEventListener("keyup", (ev) => {
        if (ev.key === " " || ev.key === "Enter") this._release("key up");
      });
      button.addEventListener("blur", () => this._release("button lost focus"));
    }
    this.shadowRoot.querySelector("button.stop")?.addEventListener("click", () => {
      this._release("stop pressed", false);
      this._call("cover", "stop_cover");
    });
    this._update();
  }

  _update() {
    if (!this._config || !this.shadowRoot.querySelector(".name")) return;
    const stateObj = this._hass?.states?.[this._config.entity];
    const name = this._config.name || stateObj?.attributes?.friendly_name || this._config.entity;
    this.shadowRoot.querySelector(".name").textContent = name;

    let stateText = "Unavailable";
    if (stateObj && stateObj.state !== "unavailable") {
      stateText = { opening: "Extending", closing: "Retracting" }[stateObj.state] || "Stopped";
    }
    this.shadowRoot.querySelector(".state").textContent = stateText;

    const serviceReady = Boolean(this._hass?.services?.ha_onecontrol?.hold_cover);
    const usable = Boolean(stateObj) && stateObj.state !== "unavailable" && serviceReady;
    for (const button of this.shadowRoot.querySelectorAll("button")) button.disabled = !usable;
    if (!usable) this._release("unavailable");

    const hint = this.shadowRoot.querySelector(".hint");
    hint.textContent = serviceReady
      ? "Press and hold to move. Release to stop."
      : "Turn on cover control in the OneControl integration's options to use this card.";
    this._showError(this._error);
  }

  _showError(text) {
    const el = this.shadowRoot.querySelector(".error");
    if (!el) return;
    el.textContent = text;
    el.hidden = !text;
  }

  // ── Hold-to-run ───────────────────────────────────────────────────────

  _press(direction, button) {
    if (this._active) this._release("other button pressed");
    const active = { direction, button, started: false, delayTimer: null, repeatTimer: null, capTimer: null };
    this._active = active;
    this._error = "";
    this._showError("");
    button.classList.add("active");
    const start = () => {
      if (this._active !== active) return;
      active.started = true;
      this._hold(active);
      active.repeatTimer = setInterval(() => this._hold(active), this._config.interval);
      active.capTimer = setTimeout(() => this._release("max hold reached"), this._config.max_hold * 1000);
    };
    if (this._config.hold_delay > 0) {
      active.delayTimer = setTimeout(start, this._config.hold_delay);
    } else {
      start();
    }
  }

  _hold(active) {
    if (this._active !== active) return;
    this._call(
      "ha_onecontrol",
      "hold_cover",
      { direction: active.direction, window: this._config.window },
      active,
    );
  }

  _release(reason, sendStop = true) {
    const active = this._active;
    if (!active) return;
    this._active = null;
    clearTimeout(active.delayTimer);
    clearInterval(active.repeatTimer);
    clearTimeout(active.capTimer);
    active.button.classList.remove("active");
    if (active.started && sendStop) this._call("cover", "stop_cover");
    this.dispatchEvent(new CustomEvent("onecontrol-release", { detail: { reason, started: active.started } }));
  }

  _call(domain, service, data = {}, active = null) {
    if (!this._hass) return;
    this._hass
      .callService(domain, service, data, { entity_id: this._config.entity })
      .catch((err) => {
        this._error = `${domain}.${service} failed: ${err?.message || err}`;
        this._showError(this._error);
        if (active && this._active === active) this._release("call failed", false);
      });
  }
}

if (!customElements.get(CARD_TYPE)) {
  customElements.define(CARD_TYPE, OneControlCoverCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TYPE,
    name: "OneControl Cover (awning/slide)",
    description: "Hold-to-run cover card for OneControl awnings and slides: press and hold to extend or retract, release to stop.",
    preview: false,
    documentationURL: "https://github.com/phurth/ha-onecontrol#awning-and-slide-card",
  });
  console.info(`%c ONECONTROL-COVER-CARD %c ${CARD_VERSION} `, "color: white; background: #03a9f4", "");
}
