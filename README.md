# Sony LSPX-P1 for Home Assistant

<p align="center">
  <img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/readme-header.png" alt="Home Assistant logo and Sony LSPX-P1 projector" height="112">
</p>

Control the [Sony LSPX-P1 portable ultra short throw projector](https://helpguide.sony.net/projector/lspxp1/v1/en/index.html) from Home Assistant over Bluetooth, without the smartphone app and without putting the projector on Wi-Fi.

- Switch it on and to standby, choose HDMI or one of the posters, and change the volume.
- Adjust brightness, focus, keystone and rotation, as on the app's control panel, and the picture settings.
- See the battery level and the HDMI status, and use everything in automations.
- Put it all on a dashboard with the [card](#dashboard-card) that comes with the integration.

<!-- HTML rather than a Markdown table: only HTML can top-align the images (valign), so the headings line up. -->
<table>
  <tr><th>Device page</th><th>Dashboard card</th></tr>
  <tr>
    <td valign="top"><img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/device-page.png" alt="The projector's device page in Home Assistant" width="400"></td>
    <td valign="top"><img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/card-standard.png" alt="The dashboard card, standard layout" width="300"></td>
  </tr>
</table>

## Requirements

- Home Assistant 2025.4 or newer with the [Bluetooth integration](https://www.home-assistant.io/integrations/bluetooth/) working.
- A Bluetooth adapter or an [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html) (with `active: true`) within range of the projector itself (not its wireless unit). Pairing through a proxy has not been verified yet.
- An LSPX-P1: other Sony projectors are not supported. Tested with firmware 3.1.15.

<!-- ha-marketplace:exclude-start -->

## Installation

### Marketplace

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=kachkaev&repository=ha-sony-lspx-p1&category=integration)

1. Click the button above, or go to **Settings → Marketplace → Add from link** and enter `https://github.com/kachkaev/ha-sony-lspx-p1`.
2. Install **Sony LSPX-P1 Projector**.

On Home Assistant 2026.10 and older, use HACS (the Marketplace's predecessor) instead: menu → **Custom repositories** → add the URL above as an **Integration**, install, then restart Home Assistant.

### Manual

Copy `custom_components/sony_lspx_p1` into your Home Assistant `config/custom_components` folder and restart.

<!-- ha-marketplace:exclude-end -->

## Setup

1. Switch the projector on (projecting or in standby).
2. In the smartphone app, make sure **Settings → Network → Restrict adding smartphones** is off.
3. Home Assistant discovers the projector automatically: **Settings → Devices & services** shows it as discovered. If not, add the integration manually:

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=sony_lspx_p1)

4. Confirm the pairing step. Home Assistant registers itself as a controller called "Home Assistant", the same way a phone does; it appears in the app under **Smartphones added** (the projector keeps up to 8).

If Home Assistant later asks you to pair again, see [Troubleshooting](#troubleshooting). The integration is available in 16 languages.

## Dashboard card

The card is laid out like the app's control panel and follows your Home Assistant theme, light or dark. Edit a dashboard, **Add card**, and pick **Sony LSPX-P1 Projector** (no extra resources to add).

| Layout | Shows, below the sources |
| --- | --- |
| `compact` | A volume slider between quieter and louder buttons |
| `standard` | The app's control panel: volume (with xLOUD), brightness, focus, keystone and screen rotation, each with its Auto checkbox or Reset button |
| `full` | Everything in `standard`, plus picture mode, the Custom mode sliders (saturation, brightness, contrast, sharpness, white balance) and the picture Reset |

<table>
  <tr><th><code>compact</code></th><th><code>standard</code></th><th><code>full</code></th></tr>
  <tr>
    <td valign="top"><img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/card-compact.png" alt="Compact layout" width="260"></td>
    <td valign="top"><img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/card-standard.png" alt="Standard layout" width="260"></td>
    <td valign="top"><img src="https://raw.githubusercontent.com/kachkaev/ha-sony-lspx-p1/main/docs/images/card-full.png" alt="Full layout" width="260"></td>
  </tr>
</table>

In the `compact` and `standard` layouts, tap the projector's icon or name to open all the controls in a dialog. In YAML:

```yaml
type: custom:sony-lspx-p1-card
entity: media_player.lspx_p1_6320 # your projector's media player
layout: standard # compact, standard or full
name: Living room projector # optional: the title in the card and its dialog; the device's name by default
```

## Entities

Everything on the card is also a regular entity, for your own dashboards and automations:

| Entities | What they do |
| --- | --- |
| Media player | Power (on ↔ standby), volume, and the source: HDMI, Weather, Clock 1–4, A day, Journey, Night dreams or Window |
| Brightness, Focus, Keystone, Screen rotation | The projection, with switches for **Auto** brightness, focus and rotation and a button to reset keystone |
| Picture mode | Preset 1–3 or Custom 1–2, with saturation, brightness, contrast, sharpness and white balance for the Custom modes and a button to reset them |
| xLOUD | Sony's loudness enhancement |
| Battery, Charge state, HDMI status | What the projector reports |
| Connection | Whether Home Assistant reaches the projector and, if not, the likely reason |
| Standby when idle in the dark | The app's setting: standby after 20 minutes in a dark room while a poster shows |
| Standby when HDMI has no signal | Standby after a time you choose without an HDMI picture (off by default; experimental, not tried on a real projector yet) |
| Initial mode, Slideshow interval, Sync clock | [Posters and the clock](#posters-clock-and-timers) |
| Smartphones added, Smartphone names | The phones and other controllers that the projector knows |
| Restrict adding smartphones | When on, a new phone has to enter a PIN shown by the projector |
| Restart | Restarts the projector (experimental) |

The daily timers, Usage time and Bluetooth signal are disabled by default: enable them on the projector's device page, under "+N disabled entities". [Details of every entity](docs/details.md#entities)

## Automation examples

Show a clock when the HDMI source has had no signal for ten minutes, and switch to standby at night:

```yaml
- alias: Projector clock when HDMI is idle
  triggers:
    - trigger: state
      entity_id: sensor.lspx_p1_6320_hdmi_status
      to: no_signal
      for: "00:10:00"
  actions:
    - action: media_player.select_source
      target:
        entity_id: media_player.lspx_p1_6320
      data:
        source: Clock 1 # always the English name: HDMI, Weather, Clock 2–4, A day, Journey, Night dreams, Window

- alias: Projector standby at night
  triggers:
    - trigger: time
      at: "23:30:00"
  actions:
    - action: media_player.turn_off
      target:
        entity_id: media_player.lspx_p1_6320
```

## Posters, clock and timers

These go beyond the app's control panel. Each has been seen to work on one projector only.

- **Weather poster.** Home Assistant can keep its picture in step with one of your weather entities: **Settings → Devices & services → Sony LSPX-P1 Projector**, **Configure** (the cog next to the projector), choose the **Weather entity**. When the weather changes while the poster is up, the projector briefly shows Clock 1 to redraw it. [Details](docs/details.md#weather-poster)
- **Clock.** The clock posters drift and ignore daylight saving, as only the app sets them. Home Assistant sets the time when a clock poster appears and once a day; **Sync clock** does it at once. [Details](docs/details.md#clock)
- **Timers and poster settings.** What the projector shows when switched on, how long each slideshow photo stays (what this changes on the photo posters was not checked), and the app's daily on and standby times (disabled by default, see [Entities](#entities)). The projector holds about a week of timers, so they fire while Home Assistant is down too; to renew them, Home Assistant has to find it showing a poster at least once a week. [Details](docs/details.md#timers-and-poster-settings)

## Removing or blocking smartphones

Three actions change the projector's **Smartphones added** list, as the app does: `sony_lspx_p1.remove_smartphone`, `sony_lspx_p1.block_smartphone` (it stays in the list but cannot control the projector) and `sony_lspx_p1.allow_smartphone`. The IDs are in the `smartphone_ids` attribute of the **Smartphones added** sensor.

```yaml
action: sony_lspx_p1.remove_smartphone
data:
  device_id: 0123456789abcdef0123456789abcdef # pick the projector in the UI editor
  smartphone_id: 3079
```

A removed phone has to be paired again, in the app, before it can control the projector. Home Assistant refuses to remove or block the entry it uses itself. [Details](docs/details.md#removing-or-blocking-smartphones)

## How it works

The integration talks to the projector over Bluetooth LE with the same [protocol](docs/protocol.md) as the official app; nothing goes over Wi-Fi. It polls once a minute and disconnects soon after, as the projector serves only one connection at a time and the smartphone app needs its turn. A change made in the app or on the projector therefore shows up within about a minute (the timers and poster settings: up to an hour, and only while a poster shows).

Switching between sources takes the projector 15–20 seconds. After a long standby it also needs about a minute to start up; a source chosen meanwhile is sent once it is ready.

While the projector is switched off or out of range, its entities are unavailable, except Restart, Connection and Standby when HDMI has no signal. They come back by themselves. [Details](docs/details.md#how-it-works)

## Limitations

- Fully switching the projector off (long press of its power button) cannot be undone remotely; Home Assistant switches between on and standby.
- Custom posters and slideshows are not supported.
- Sony's settings that switch the projector on or to standby as your smartphone comes and goes may react to Home Assistant too. If that happens, switch them off in the app.
- The pairing belongs to the Bluetooth adapter or proxy that made it. With several in range, Home Assistant may connect through another one, which the projector rejects. To keep connections off an ESPHome proxy, set `active: false` under its `bluetooth_proxy` (this affects all its devices).

[Details](docs/details.md#limitations)

## Troubleshooting

- **Entities are unavailable**: the **Connection** sensor on the device page says why, as far as Home Assistant can tell. **Probably in use elsewhere** usually means that Sony's app is connected, perhaps in the background: close it, and do not let it use the phone's location at all times. **Refusing connections**, or **Not heard** with the projector on and near, can also mean that "Home Assistant" was denied or removed in the app: see **Asked to pair again** below, even if you were not asked.
- **"The projector did not respond"**: if the official app does not work either, press the recessed **RESET** button next to the DC IN jack; settings and pairings survive.
- **Pairing fails**: check that **Restrict adding smartphones** is off, that the projector is on and close to the Bluetooth adapter, and that Sony's app is closed. Pairing can take up to a minute.
- **Asked to pair again**: look for "Home Assistant" under **Smartphones added** in the app. If it is set to **Deny**, set it to **Allow**, then submit in Home Assistant if it is asking; if it is no longer there, pair again. If Home Assistant does not ask, or that does not help, delete the projector's entry in Home Assistant (only step 1 of [Removal](#removal)) and add it again.

Lasting problems also appear under **Settings → Repairs**, with what to try. More cases are in the [details](docs/details.md#troubleshooting).

When [opening an issue](https://github.com/kachkaev/ha-sony-lspx-p1/issues), attach the diagnostics (device page, ⋮ → **Download diagnostics**); they leave out Bluetooth addresses and smartphone names. A debug log helps too, but edit the Bluetooth addresses out of it first.

## Removal

1. **Settings → Devices & services → Sony LSPX-P1 Projector**, then ⋮ next to the projector → **Delete**.
2. In the smartphone app, remove "Home Assistant" under **Smartphones added**, so that it no longer takes one of the 8 places.
3. To remove the files too, uninstall the integration in the Marketplace (or HACS), or delete `config/custom_components/sony_lspx_p1` if you copied it by hand, and restart Home Assistant. Remove the dashboard cards that use `custom:sony-lspx-p1-card` as well.

<!-- ha-marketplace:exclude-start -->

## Development

[docs/architecture.md](docs/architecture.md) explains how the parts of the integration fit together and where to start with a change.

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv -r requirements_test.txt
tools/check.sh                            # ruff, mypy (strict) and the tests with coverage
tools/check.sh lint                       # only ruff and mypy
tools/check.sh test tests/test_clock.py   # only some tests, without coverage
```

`tools/lspx_cli.py` drives a projector from the command line with the integration's own client (it needs a terminal that is allowed to use Bluetooth):

```bash
.venv/bin/python tools/lspx_cli.py pair --name "My laptop"
.venv/bin/python tools/lspx_cli.py state
.venv/bin/python tools/lspx_cli.py set brightness 70
.venv/bin/python tools/lspx_cli.py power off --watch 10
.venv/bin/python tools/lspx_cli.py controllers   # "Smartphones added" with ids, marking this controller
.venv/bin/python tools/lspx_cli.py remove 3079   # or block / allow; never this controller's own entry
.venv/bin/python tools/lspx_cli.py weather 7   # send a Weather poster code (1–11); without one, read it
.venv/bin/python tools/lspx_cli.py weather 7 --redraw   # and show the poster again as Home Assistant does
.venv/bin/python tools/lspx_cli.py probe   # every read-only command in turn, written to lspx-probe-<date>-<time>.txt
```

Some things can only be checked by someone looking at the projector: [docs/at-the-projector.md](docs/at-the-projector.md) describes a guided session for that. Sittings with other projectors and firmware are welcome.

`tools/probes/` holds the scripts used to reverse-engineer the protocol and `tools/control_panel/` a small web UI for testing.
`tools/brand/` has the sources of the brand icon and the README header (a 3D model rendered with three.js, plus a line-art alternative); see its README.
`tools/screenshots/` runs Home Assistant with a simulated projector and takes the README screenshots; see its README.
Its extra packages are installed with the constraints file that ships with the Home Assistant release the test requirements brought in, so the frontend and the rest match that release:

```bash
uv pip install --python .venv -r requirements_demo.txt \
  -c "$(.venv/bin/python -c 'import homeassistant, pathlib; print(pathlib.Path(homeassistant.__file__).parent / "package_constraints.txt")')"
```

<!-- ha-marketplace:exclude-end -->

## Disclaimer

This project is not affiliated with or endorsed by Sony. The protocol was worked out for interoperability with hardware the author owns. Use at your own risk.

## Licence

[BSD 3-Clause](LICENSE.md)
