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
 *
 * A second card, custom:onecontrol-cover-button, is a compact button for the
 * same cover: tap it and these controls open in a pop-up. The same controls are
 * also a Tile card feature (custom:onecontrol-hold-controls).
 */

const CARD_TYPE = "onecontrol-cover-card";
const CARD_VERSION = "0.2.0";
const BUTTON_TYPE = "onecontrol-cover-button";
const FEATURE_TYPE = "onecontrol-hold-controls";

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
    merged.embedded = merged.embedded === true; // inside the button's pop-up: no frame or title
    merged.feature = merged.feature === true; // a Tile card feature row: compact, no frame or hint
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
    this.toggleAttribute("embedded", c.embedded || c.feature);
    this.toggleAttribute("feature", c.feature);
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
        :host([embedded]) ha-card {
          padding: 0; box-shadow: none; border: none; background: none;
          --ha-card-border-width: 0; --ha-card-box-shadow: none; --ha-card-background: transparent;
        }
        :host([embedded]) .head { display: none; }
        :host([feature]) .hint { display: none; }
        :host([feature]) .error { margin-top: 4px; }
        :host([feature]) .row { gap: 8px; }
        :host([feature]) button {
          flex-direction: row; justify-content: center; gap: 6px; padding: 0 8px;
          min-height: var(--feature-height, 42px); height: var(--feature-height, 42px);
          border-radius: var(--feature-border-radius, 12px); font-size: 0.9em;
        }
        :host([feature]) button.dir { min-height: var(--feature-height, 42px); }
        :host([feature]) button.stop { padding: 0 12px; }
        :host([feature]) button.stop span { display: none; }
        :host([feature]) ha-icon { --mdc-icon-size: 20px; }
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
      : "Turn on hold-to-run cover control in the OneControl integration's options to use this card.";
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

/**
 * Compact cover button: icon, name and state. Tap it to open the hold-to-run
 * controls in a pop-up (an embedded onecontrol-cover-card), so the dashboard
 * stays clean. Closing the pop-up in any way releases a hold in progress.
 *
 * Config: entity (required), name, icon, plus the hold options of
 * onecontrol-cover-card (window, interval, hold_delay, max_hold, show_stop,
 * extend_label, retract_label), passed to the controls in the pop-up.
 */
class OneControlCoverButton extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._config = null;
    this._popup = null; // { overlay, controls, onKey }
  }

  setConfig(config) {
    if (!config || typeof config.entity !== "string" || !config.entity.startsWith("cover.")) {
      throw new Error("Set 'entity' to a OneControl cover, e.g. cover.awning");
    }
    this._config = { ...config };
    this._closePopup();
    this._build();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
    if (this._popup) this._popup.controls.hass = hass;
  }

  getCardSize() {
    return 1;
  }

  static getStubConfig(hass) {
    return OneControlCoverCard.getStubConfig(hass);
  }

  static getConfigForm() {
    const base = OneControlCoverCard.getConfigForm().schema;
    return {
      schema: [
        base[0],
        base[1],
        { name: "icon", selector: { icon: {} } },
        ...base.slice(2),
      ],
    };
  }

  disconnectedCallback() {
    this._closePopup();
  }

  _icon(stateObj) {
    if (this._config.icon) return this._config.icon;
    if (stateObj?.attributes?.icon) return stateObj.attributes.icon;
    const name = `${this._config.name || ""} ${stateObj?.attributes?.friendly_name || ""} ${this._config.entity}`.toLowerCase();
    return name.includes("slide") ? "mdi:arrow-expand-horizontal" : "mdi:awning-outline";
  }

  _build() {
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { cursor: pointer; height: 100%; }
        button.tile {
          all: unset; box-sizing: border-box; width: 100%; height: 100%;
          display: flex; align-items: center; gap: 12px; padding: 10px 12px; cursor: pointer;
        }
        button.tile:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; border-radius: var(--ha-card-border-radius, 12px); }
        .icon {
          flex: none; width: 40px; height: 40px; border-radius: 50%;
          display: flex; align-items: center; justify-content: center;
          background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.15); color: var(--primary-color);
        }
        .moving .icon { background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .unavailable .icon { background: var(--secondary-background-color); color: var(--disabled-text-color); }
        .text { min-width: 0; display: flex; flex-direction: column; }
        .name { font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--primary-text-color); }
        .state { font-size: 0.85em; color: var(--secondary-text-color); }
      </style>
      <ha-card>
        <button class="tile" aria-haspopup="dialog">
          <span class="icon"><ha-icon></ha-icon></span>
          <span class="text"><span class="name"></span><span class="state"></span></span>
        </button>
      </ha-card>`;
    this.shadowRoot.querySelector("button.tile").addEventListener("click", () => this._openPopup());
    this._update();
  }

  _texts() {
    const stateObj = this._hass?.states?.[this._config.entity];
    const name = this._config.name || stateObj?.attributes?.friendly_name || this._config.entity;
    let state = "Unavailable";
    if (stateObj && stateObj.state !== "unavailable") {
      state = { opening: "Extending", closing: "Retracting" }[stateObj.state] || "Stopped";
    }
    return { stateObj, name, state };
  }

  _update() {
    if (!this._config || !this.shadowRoot.querySelector(".name")) return;
    const { stateObj, name, state } = this._texts();
    this.shadowRoot.querySelector(".name").textContent = name;
    this.shadowRoot.querySelector(".state").textContent = state;
    this.shadowRoot.querySelector("ha-icon").setAttribute("icon", this._icon(stateObj));
    const tile = this.shadowRoot.querySelector("button.tile");
    tile.classList.toggle("moving", state === "Extending" || state === "Retracting");
    tile.classList.toggle("unavailable", state === "Unavailable");
    tile.setAttribute("aria-label", `${name}, ${state}`);
    if (this._popup) {
      this._popup.overlay.querySelector(".title").textContent = name;
      this._popup.overlay.querySelector(".subtitle").textContent = state;
    }
  }

  _openPopup() {
    if (this._popup || !this._config) return;
    const overlay = document.createElement("div");
    overlay.className = "onecontrol-cover-popup";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.innerHTML = `
      <style>
        .onecontrol-cover-popup {
          position: fixed; inset: 0; z-index: 1000; display: flex; align-items: center; justify-content: center;
          background: rgba(0, 0, 0, 0.5); padding: 16px; box-sizing: border-box;
          font-family: var(--paper-font-body1_-_font-family, var(--ha-font-family-body, Roboto, sans-serif));
        }
        .onecontrol-cover-popup .dialog {
          width: 100%; max-width: 440px; box-sizing: border-box; padding: 16px 20px 20px;
          border-radius: var(--ha-dialog-border-radius, 24px);
          background: var(--ha-dialog-surface-background, var(--card-background-color, #fff));
          color: var(--primary-text-color); box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35);
        }
        .onecontrol-cover-popup .dialog:focus { outline: none; }
        .onecontrol-cover-popup header { display: flex; align-items: flex-start; gap: 8px; margin-bottom: 16px; }
        .onecontrol-cover-popup .heading { flex: 1; min-width: 0; }
        .onecontrol-cover-popup .title { font-size: 1.25em; font-weight: 500; }
        .onecontrol-cover-popup .subtitle { color: var(--secondary-text-color); font-size: 0.9em; }
        .onecontrol-cover-popup button.close {
          all: unset; cursor: pointer; width: 40px; height: 40px; border-radius: 50%;
          display: flex; align-items: center; justify-content: center; color: var(--primary-text-color);
        }
        .onecontrol-cover-popup button.close:focus-visible { outline: 2px solid var(--primary-color); }
        .onecontrol-cover-popup footer { margin-top: 16px; display: flex; justify-content: flex-end; }
        .onecontrol-cover-popup button.more {
          all: unset; cursor: pointer; color: var(--primary-color); font-weight: 500; padding: 6px 8px; border-radius: 8px;
        }
      </style>
      <div class="dialog" tabindex="-1">
        <header>
          <div class="heading"><div class="title"></div><div class="subtitle"></div></div>
          <button class="close" aria-label="Close"><ha-icon icon="mdi:close"></ha-icon></button>
        </header>
        <div class="controls"></div>
        <footer><button class="more">More info</button></footer>
      </div>`;

    const controls = document.createElement(CARD_TYPE);
    const { name: _n, icon: _i, type: _t, ...holdConfig } = this._config;
    controls.setConfig({ ...holdConfig, embedded: true });
    overlay.querySelector(".controls").appendChild(controls);

    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay) this._closePopup();
    });
    overlay.querySelector("button.close").addEventListener("click", () => this._closePopup());
    overlay.querySelector("button.more").addEventListener("click", () => {
      this._closePopup();
      this.dispatchEvent(
        new CustomEvent("hass-more-info", {
          detail: { entityId: this._config.entity },
          bubbles: true,
          composed: true,
        }),
      );
    });
    const onKey = (ev) => {
      if (ev.key === "Escape") this._closePopup();
    };
    document.addEventListener("keydown", onKey);

    this._popup = { overlay, controls, onKey };
    document.body.appendChild(overlay);
    controls.hass = this._hass;
    this._update();
    overlay.querySelector(".dialog").focus();
  }

  _closePopup() {
    const popup = this._popup;
    if (!popup) return;
    this._popup = null;
    document.removeEventListener("keydown", popup.onKey);
    // Removing the controls releases any hold in progress (sends STOP).
    popup.overlay.remove();
    this.dispatchEvent(new CustomEvent("onecontrol-popup-closed"));
    this.shadowRoot.querySelector("button.tile")?.focus();
  }
}

/**
 * Tile card feature: hold-to-run Extend / Stop / Retract in a row under Home
 * Assistant's standard Tile card. The entity comes from the tile. Takes the
 * hold options of onecontrol-cover-card (window, interval, hold_delay,
 * max_hold, show_stop, extend_label, retract_label) in YAML.
 *
 *   type: tile
 *   entity: cover.awning
 *   features:
 *     - type: custom:onecontrol-hold-controls
 */
class OneControlHoldControlsFeature extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._context = null;
    this._stateObj = null;
    this._controls = null;
    this._entity = null;
  }

  static getStubConfig() {
    return { type: `custom:${FEATURE_TYPE}` };
  }

  setConfig(config) {
    if (!config) throw new Error("Invalid configuration");
    this._config = { ...config };
    this._entity = null; // rebuild with the new options
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  // Newer Home Assistant passes the tile's entity in `context`, older in `stateObj`.
  set context(context) {
    this._context = context;
    this._render();
  }

  set stateObj(stateObj) {
    this._stateObj = stateObj;
    this._render();
  }

  _entityId() {
    return this._context?.entity_id || this._stateObj?.entity_id || null;
  }

  _render() {
    const entityId = this._entityId();
    if (!entityId || !entityId.startsWith("cover.")) {
      this._controls?.remove();
      this._controls = null;
      this._entity = null;
      return;
    }
    if (this._entity !== entityId || !this._controls) {
      this._controls?.remove();
      const { type: _t, ...holdConfig } = this._config;
      const controls = document.createElement(CARD_TYPE);
      controls.setConfig({ ...holdConfig, entity: entityId, feature: true });
      this.shadowRoot.innerHTML = "<style>:host { display: block; padding: 0 12px 12px; }</style>";
      this.shadowRoot.appendChild(controls);
      this._controls = controls;
      this._entity = entityId;
    }
    if (this._hass) this._controls.hass = this._hass;
  }
}

function oneControlCoverSupported(hassOrStateObj, context) {
  // Newer Home Assistant: supported(hass, context); older: supported(stateObj).
  const stateObj = context?.entity_id
    ? hassOrStateObj?.states?.[context.entity_id]
    : hassOrStateObj;
  return Boolean(
    stateObj &&
      typeof stateObj.entity_id === "string" &&
      stateObj.entity_id.startsWith("cover.") &&
      stateObj.attributes &&
      "table_id" in stateObj.attributes &&
      "raw_status" in stateObj.attributes,
  );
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

if (!customElements.get(BUTTON_TYPE)) {
  customElements.define(BUTTON_TYPE, OneControlCoverButton);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: BUTTON_TYPE,
    name: "OneControl Cover Button (awning/slide)",
    description: "Compact cover button for OneControl awnings and slides: tap it for hold-to-run Extend/Retract controls in a pop-up.",
    preview: false,
    documentationURL: "https://github.com/phurth/ha-onecontrol#awning-and-slide-card",
  });
}

if (!customElements.get(FEATURE_TYPE)) {
  customElements.define(FEATURE_TYPE, OneControlHoldControlsFeature);
  window.customCardFeatures = window.customCardFeatures || [];
  window.customCardFeatures.push({
    type: FEATURE_TYPE,
    name: "OneControl hold-to-run controls",
    supported: oneControlCoverSupported,
    configurable: false,
  });
}
