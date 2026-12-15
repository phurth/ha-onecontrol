# ha-onecontrol

Home Assistant HACS integration for OneControl BLE gateways (Lippert/LCI).

Connects directly to OneControl BLE gateways via the HA Bluetooth stack, authenticates using the TEA protocol, and creates native HA entities for RV device monitoring and control.
> **Disclaimer:** This is an independent community integration and is not affiliated with, endorsed by, or supported by Lippert Components or any of its affiliates. Use it at your own risk.

## Contents

- [Installation](#installation)
  - [HACS (recommended)](#hacs-recommended)
  - [Manual](#manual)
- [Configuration](#configuration)
  - [Push-to-Pair gateways (newer)](#push-to-pair-gateways-newer)
  - [PIN-based gateways](#pin-based-gateways)
- [PIN Gateway Requirements](#pin-gateway-requirements)
  - [Direct USB Bluetooth adapter (supported)](#direct-usb-bluetooth-adapter-supported)
  - [More than one Bluetooth adapter or proxy](#more-than-one-bluetooth-adapter-or-proxy)
  - [ESPHome Bluetooth Proxy (not supported for PIN gateways)](#esphome-bluetooth-proxy-not-supported-for-pin-gateways)
  - [Experimental: pre-bond the ESP32 to the gateway](#experimental-pre-bond-the-esp32-to-the-gateway)
- [Confirmed gateways](#confirmed-gateways)
  - [What will not appear](#what-will-not-appear)
- [Supported Devices](#supported-devices)
- [Cover control](#cover-control)
- [Awning and slide card](#awning-and-slide-card)
- [Hold-to-run from automations and physical buttons](#hold-to-run-from-automations-and-physical-buttons)
- [Screenshots](#screenshots)
- [License](#license)

## Installation

### HACS (recommended)

1. Add this repository as a custom repository in HACS

2. Install "OneControl"

3. Restart Home Assistant

4. Go to Settings → Devices & Services → Add Integration → OneControl

### Manual

Copy `custom\_components/onecontrol/` to your HA `config/custom\_components/` directory.

## Configuration

During setup, the integration discovers OneControl gateways via BLE advertisements. You will be asked to select your **gateway type** — check your RV's control panel:

| Gateway type | How to identify |
| - | - |
| **Push-to-Pair** | Has a "Connect" control on the RV panel — a physical button on some models, an on-screen button on touchscreen panels such as the Unity X270L |
| **PIN-based** | No Connect control — uses only the 6-digit PIN sticker |

> **The Connect-button test isn't always definitive.** Some gateways — notably the **Unity X1.5** — ship in both variants: some units require PIN bonding, while others use a "just works" pairing that the integration handles as **Push-to-Pair**, even though the unit has only a PIN sticker and no Connect button. If you pick **PIN** and setup fails to connect (or repeatedly disconnects), **delete the entry and re-add it as Push-to-Pair** — you can leave the button step and just enter the PIN. On these gateways the PIN is still used, just at a different layer, so Push-to-Pair with your sticker PIN is the correct choice even with no physical button to press.

### Push-to-Pair gateways (newer)

1. Select **Push-to-Pair** when prompted

2. Press the Connect control on your RV panel **while the config flow is waiting on that
   step** — physical button on some models, on-screen button on touchscreen panels

3. Enter the 6-digit PIN from the gateway sticker

4. Works with both ESPHome Bluetooth Proxy and direct USB adapters

> **The order matters.** If you enter the PIN without having pressed Connect while the flow
> was waiting, setup appears to succeed — every entity is created — but they all sit
> **unavailable**, because the gateway never authenticated the session. That symptom (a full
> set of entities, none of them reporting) means the pairing step was missed, not that the
> integration failed to find your devices. Delete the config entry and re-add it, timing a
> fresh Connect press to the prompt.

### PIN-based gateways

1. Select **PIN** when prompted

2. Enter the 6-digit PIN from the gateway sticker

3. **Before initial setup/pairing, temporarily disable ESPHome Bluetooth proxies** so Home Assistant is forced to pair through the host's internal/direct Bluetooth adapter

4. **Requires a direct USB Bluetooth adapter** — see [PIN Gateway Requirements](#pin-gateway-requirements) below

## PIN Gateway Requirements

PIN-based gateways can require a BLE passkey exchange during bonding that requires direct access to the host's BlueZ Bluetooth stack.

### Direct USB Bluetooth adapter (supported)

The integration registers a BlueZ D-Bus agent that provides the passkey automatically during bonding. No manual steps required beyond entering the PIN in the config flow. This path is confirmed working.

What matters is reaching the host's BlueZ stack over D-Bus, not running on bare metal. A
containerised Home Assistant works provided the host's D-Bus socket is proxied in — a Core
install in an Incus/LXC container on Ubuntu, using the host's built-in Intel AX211 adapter
through a D-Bus socket proxy, is confirmed working with no USB dongle and no Bluetooth proxy.

**Compatible hardware:** the Raspberry Pi's built-in Bluetooth adapter, or any USB Bluetooth dongle recognized by the HA host. To extend range as much as possible, a USB adapter with an antenna is highly recommended.

### More than one Bluetooth adapter or proxy

A bond (pairing) belongs to the one Bluetooth adapter that made it, and only that adapter can log in to the gateway. Home Assistant normally picks whichever adapter or proxy it rates best for each connection, so on a host with a second adapter or an ESPHome proxy it could connect through one without the bond, which fails (all OneControl entities go unavailable).

For a gateway that pairs, the integration therefore connects **only through the adapter holding the bond**, even when another adapter or a proxy has a stronger signal. If that adapter can't reach the gateway, it waits and retries rather than trying a path that can't log in. A proxy that has logged in before (for example a pre-bonded ESP32, below) is used only when no bonded local adapter can take the connection.

The gateway device gets a diagnostic **Bonded Adapter** sensor (for gateways that pair) showing the adapter's address, its `hciN` name and the path the connection currently uses. Gateways that never pair, such as most IDS-CAN gateways, are unaffected.

### ESPHome Bluetooth Proxy (not supported for PIN gateways)

ESPHome proxies forward GATT operations but do not relay BLE passkey/pairing events back to the HA host. The passkey exchange must happen on the device with the BLE radio, which is the ESP32 — but the ESP32 has no way to receive the PIN from HA during a live pairing attempt.

**Push-to-Pair gateways work normally through ESPHome proxies.** Only PIN gateways are affected. A Push-to-Pair gateway pairs with the proxy itself (no passkey needed), and the proxy keeps that pairing in its own flash. Once the proxy has logged in, the integration reuses that pairing on later connects instead of pairing again each time.

If the pairing is lost anyway, the gateway refuses every connection with "Insufficient authentication" (or "Insufficient encryption") and accepts a new pairing only while **Connect** is pressed. After a few refusals in a row the integration stops retrying every few seconds, raises a repair notice under **Settings → System → Repairs** asking you to press Connect on the panel, and tries again every 30 seconds. After you press Connect it reconnects within about 30 seconds (sooner on gateways that advertise their open pairing window). Some gateways stall on the first pairing after Connect; the integration then gives up on it after 15 seconds and tries again within a few seconds, while the Connect window is still open. If it hasn't reconnected within a minute, press Connect again. The notice clears itself once the gateway accepts the connection.

### Experimental: pre-bond the ESP32 to the gateway

It is possible to bond an ESP32 proxy device directly to the gateway before deploying it as a proxy. The bond is stored in the ESP32's NVS flash and survives OTA firmware updates (as long as flash is not erased). Once bonded, the proxy can connect to the gateway without a passkey exchange, and the integration handles application-layer authentication as normal.

This approach is experimental and has not yet been field-validated end to end — if you try it, please report results (success or failure) on the [issue tracker](https://github.com/phurth/ha-onecontrol/issues). If you are attempting this, use the [`docs/pairing_test.yml`](docs/pairing_test.yml) ESPHome configuration; the full step-by-step procedure is in that file's header comments. Key requirements:

- Both the pairing helper firmware and the production proxy firmware must use the **Bluedroid** BLE stack (not NimBLE) — bond storage is not compatible between the two stacks. Bluedroid is currently the ESPHome default, but keep the helper's `sdkconfig_options` block in the production proxy config as insurance.

- Flash the pairing helper to the **exact device** that will serve as the proxy — bonds are not transferable between ESP32 units

- The BLE passkey must be entered as an **integer** (a sticker PIN of "012345" is `passkey: 12345` — leading zeros are stripped; YAML would otherwise parse it as octal). The leading zero *does* still matter for the PIN entered in the integration's config flow.

- OTA-flash the production proxy firmware **without erasing flash** after bonding

- On HA 2026.6+, check the proxy's Bluetooth scanner mode: the "Auto" default can leave proxies passive-only when a local adapter is also present. If the gateway isn't discovered or connections fail, set the proxy's Scanning mode to **Active** in the Bluetooth integration options.

## Confirmed gateways

Models community members have reported working, and how they pair:

| Gateway | Pairing | Notes |
| - | - | - |
| **Unity X270D** | Push-to-Pair, no PIN required | The hardware this integration was developed against |
| **Unity X270L** (27478-N) | Push-to-Pair + sticker PIN | Connect button is on-screen on the touchscreen panel ([#11](https://github.com/phurth/ha-onecontrol/issues/11)) |
| **Unity X180T** | Push-to-Pair | IDS-CAN over BLE ([#8](https://github.com/phurth/ha-onecontrol/issues/8)) |
| **Unity X1.5** | Either — ships in both variants | If PIN setup fails, re-add as Push-to-Pair ([#9](https://github.com/phurth/ha-onecontrol/issues/9)) |

This list is not exhaustive — other OneControl gateways are expected to work. If yours does,
opening an issue to say so helps fill this table in.

Note that close siblings can still differ: the X270D completes Push-to-Pair without a PIN at
all, while the X270L asks for the sticker PIN after the Connect press. If the flow asks for a
PIN, enter it; if it does not, nothing is wrong.

### What will not appear

Only equipment on the Lippert bus is visible to the gateway, so anything the OneControl panel
and the official app cannot control will not show up in Home Assistant either. Third-party
appliances are the usual case — Coleman-Mach thermostats, for example, are wired independently
and produce no climate entities. If a device is missing here but also absent from the Lippert
panel, that is the hardware layout rather than an integration fault.

## Supported Devices

- **Switches** — Relay-controlled devices (lights, water pump, water heaters, tank heater)

- **Dimmable Lights** — Brightness control with Blink/Swell effects (Slow/Medium/Fast)

- **RGB Lights** — Color control with 7 effects (Blink, Swell, Strobe, Color Cycle, etc.)

- **HVAC Climate Zones** — Heat/Cool/Heat+Cool modes, fan speed, temperature setpoints. The gateway does not report which modes a zone supports or how low its thermostat goes, so every zone offers all modes and 40–95 °F by default. To match your coach (for example an A/C-only zone, or a thermostat that will not go below 47 °F), open **Configure** on the integration, tick *Set modes, setpoint limits and heat sources for each climate zone*, and choose the modes and range for each zone. On the same page you can declare a zone's heat sources so its "Prefer Gas" / "Prefer Heat Pump" presets are offered straight away instead of only after that heat source has been used. Settings stay with the zone if the gateway renumbers its devices.

- **Tank Sensors** — Fresh, grey, black tank levels (%)

- **Covers (awnings, slides)** — H-Bridge status (Opening/Closing/Stopped). Moving them is **off by default**: timed open/close and hold-to-run are two separate opt-ins under **Configure**. See [Cover control](#cover-control).

- **Generator** — Start/stop control with status monitoring

- **System Sensors** — Voltage, temperature, device count, table ID, protocol version

- **In-Motion Lockout** — Safety binary sensor + clear button

- **Data Health** — Binary sensor showing if gateway data stream is active

- **Diagnostics** — One-click state dump from Settings → Devices & Services → OneControl → ⋮ → Download diagnostics

- **DTC Fault Codes** — 1,934 diagnostic trouble codes with HA event firing for gas appliance faults

## Cover control

> **Off by default, and every part of it is opt-in.** The awnings and slides are driven by H-bridge motors with no
> limit switches and no automatic supervision. Any way of moving them from Home Assistant can damage an awning or
> slide, through an obstruction, over-extension or a run that doesn't stop when it should. Only turn cover control
> on if you understand and accept that risk.

There are two separate ways Home Assistant can move a cover. Each has its own tick box under
**Settings → Devices & services → OneControl → Configure**; turn on either, both or neither.

| | **Timed open/close** | **Hold-to-run** |
|---|---|---|
| Started by | Home Assistant's standard cover controls: the open/close buttons in a cover's dialog, cover cards, voice assistants, automations (`cover.open_cover` / `cover.close_cover`) | The `ha_onecontrol.hold_cover` action: the OneControl dashboard cards below, or an automation driven by a held button |
| How long it runs | One command runs the motor for the cover's **travel time**, then stops it, even if nothing else is sent | Only while hold signals keep arriving; it stops within about a second after they stop |
| Limits | Travel time, plus a failsafe stop derived from it | The card's `max_hold` (default 30 s) and a 120 s hard limit |
| Settings | **Timing control** page (shown when timed control is on): a fallback travel time, and optional extend/retract times per cover | Card options (below) |

Neither path needs anyone to be watching the cover. A timed command keeps the motor running for the whole travel
time on its own. A hold can be kept going from a remote dashboard or by an automation. What hold-to-run adds is
that the motor stops by itself when the signals stop (button released, app closed, connection lost).

With either path on, the covers appear as cover entities and can always be stopped (`cover.stop_cover`). With only
hold-to-run on, a cover's open/close buttons are hidden and `cover.open_cover` / `cover.close_cover` are refused.
With both off, covers appear as state-only sensors.

Upgrading from 1.0.61 or earlier: if cover control was on, it carries over as **timed open/close**. Hold-to-run
stays off until you tick it.

## Awning and slide card

Awning and slide motors only run while their panel button is held. With **hold-to-run** turned on, the integration adds a dashboard card that works the same way: **press and hold Extend or Retract to move, let go to stop.**

Add it from the dashboard card picker (**OneControl Cover (awning/slide)**; search "OneControl" or "cover") or in YAML:

```yaml
type: custom:onecontrol-cover-card
entity: cover.awning
```

| Option | Default | |
|---|---|---|
| `entity` | | The OneControl cover (required) |
| `name` | entity name | |
| `window` | `1.0` | Seconds each signal keeps the motor running (0.3–5) |
| `interval` | `300` | Milliseconds between signals while held (kept to at most half the window) |
| `hold_delay` | `0` | Milliseconds to hold before the cover starts moving, e.g. `1000` for slides |
| `max_hold` | `30` | Seconds; the card stops after this even if the button is still held |
| `extend_label` / `retract_label` | Extend / Retract | Button labels |
| `show_stop` | `true` | `false` hides the Stop button. Releasing Extend/Retract already stops the card's own moves; Stop also stops a run started elsewhere (another card, the more-info dialog, an automation) |

**Compact button.** For a cleaner dashboard, use **OneControl Cover Button (awning/slide)** instead: a small
button showing the cover's name and state. Tap it and the Extend / Stop / Retract hold controls open in a pop-up;
closing the pop-up (✕, tapping outside it, Escape) releases a hold in progress. **More info** in the pop-up opens
Home Assistant's standard dialog for the cover.

```yaml
type: custom:onecontrol-cover-button
entity: cover.awning
```

It takes the options above, plus `icon`. (Home Assistant's own more-info dialog for a cover can't show
hold-to-run controls, so the button uses its own pop-up.)

**Tile card feature.** To keep Home Assistant's standard Tile card, add the hold controls to it as a feature:
**Add feature → OneControl hold-to-run controls** in the Tile card editor, or in YAML:

```yaml
type: tile
entity: cover.awning
features:
  - type: custom:onecontrol-hold-controls
```

The feature shows Extend / Stop / Retract in a row under the tile (tapping the tile still opens the standard
more-info dialog). Its options (`window`, `max_hold`, `show_stop`, labels…) are set in YAML.

How it stays safe:

- **Release stops it:** letting go, a cancelled touch, the mouse leaving the button, the page being hidden or the window losing focus all stop the cover at once.
- **Backstop if the release is lost:** while held, the card keeps telling the integration to keep moving (`ha_onecontrol.hold_cover`), and each signal only lasts `window` seconds. If the signals stop for any other reason, such as the phone sleeping or the connection dropping, the cover stops on its own within the window.
- **No accidental full runs:** there's no tap-to-open. The Stop button stops the cover at any time.
- **Runs while held:** the configured travel time doesn't end a held move (stopping and restarting would pause the motor while a new session opens). The card's `max_hold` (default 30 s) and a 120 s hard limit cap it; normal open/close still runs for the travel time.

The cards ship with the integration and are loaded when either cover control path is on; they need no extra installation. Their buttons work only with **hold-to-run** turned on, and otherwise say so.

## Hold-to-run from automations and physical buttons

With **hold-to-run** turned on, the cards use the `ha_onecontrol.hold_cover` action, which works anywhere: each call keeps the cover moving for `window` seconds (default 1), and the cover stops when the calls stop.

**Physical buttons (Home Assistant 2026.12 or newer):** 2026.12's **Button held** trigger repeats at an interval while a physical button is held, for example a Zigbee remote through ZHA. Point it at `hold_cover`:

```yaml
alias: Awning out while the remote button is held
mode: single
triggers:
  - trigger: button.held
    target:
      entity_id: event.awning_remote_button_1
    options:
      interval:
        milliseconds: 400
actions:
  - action: ha_onecontrol.hold_cover
    target:
      entity_id: cover.awning
    data:
      direction: open   # or close
      window: 1
```

- Repeat the call well inside the window (an interval of about half the window), so one late repeat doesn't stop the cover.
- For an instant stop on release, add a second automation: **Button hold ended** → `cover.stop_cover`. It's optional, because the window stops the cover anyway.
- The button must report both the start and the end of a hold for **Button held** to repeat (most ZHA remotes do).
- Home Assistant stops repeating after 30 seconds of holding. A slide that takes longer needs a timed open/close (with timed control turned on), which runs for its configured travel time.

## Screenshots
Gateway Device
<img width="2036" height="642" alt="image" src="https://github.com/user-attachments/assets/7df9fafc-f233-48e0-897c-bfcb450eebf3" />
Example Entities
<img width="1344" height="2106" alt="image" src="https://github.com/user-attachments/assets/156051c5-c65b-4912-ba77-1e6ec49b15dc" />
Additional Example
<img width="877" height="2662" alt="image" src="https://github.com/user-attachments/assets/3f133e11-d92e-4475-82d8-2a4ebf8f61e6" />

## License

MIT

