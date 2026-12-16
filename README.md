<p align="center">
  <img src="assets/logo.png" width="320"
       alt="Badge reading HOME ASSISTANT over PUFFCO PEAK, with a Peak Pro, a Home Assistant house, a Bluetooth link and temperature controls on a circuit-board field.">
</p>

# Puffco Peak for Home Assistant

A custom integration that connects Home Assistant to a **Puffco Peak Pro** over
Bluetooth and exposes its live state and controls as entities. It speaks the
device's own LORAX protocol directly, so nothing leaves your network and no
cloud account is involved.

This is a port of the protocol work from
[puffco-peak-control](https://github.com/magikh0e/puffco-peak-control) (the
browser app) and [puffco-lorax-decode](https://github.com/magikh0e/puffco-lorax-decode)
(the Python client and protocol notes) into Home Assistant's Bluetooth stack.

> Not affiliated with Puffco. Use it only with a device you own.

## Status

Working. Connecting, bonding, live state, and the full control surface have been
confirmed on a real Peak Pro: it bonds and unlocks over a local adapter, streams
temperature and battery, and drives the heat cycle, stealth, the lantern, and
profile edits from Home Assistant.

Peak Pro only for now. The Proxy uses a different value layout and can follow.
Peak Pros on firmware older than `AB` use the legacy Bluetooth layout and are
not supported.

## Requirements

- A **local Bluetooth adapter on the Home Assistant host** (built in or a USB
  dongle) within range of the Peak. The device needs a bonded, encrypted link,
  and bonding over an ESPHome Bluetooth proxy is not supported today, so a local
  adapter is required.
- The Peak must be **paired (bonded) with the Home Assistant host**. The first
  time you connect, put the Peak in **pairing mode** (hold the button until the
  logo glows blue) so the host can bond with it.
- One connection at a time: while Home Assistant holds the Peak, the phone app
  cannot connect to it, and vice versa.

## Install

### HACS

Puffco Peak is in the HACS default list, so you can find it by searching:

1. In HACS, search for **Puffco Peak** and open it.
2. Select **Download**.
3. Restart Home Assistant.

Or open it in your Home Assistant's HACS directly:

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=magikh0e&repository=ha-puffco-peak&category=integration)

### HACS custom repository

If the search doesn't find it, add the repository yourself:

1. HACS, three-dot menu, **Custom repositories**.
2. Add `https://github.com/magikh0e/ha-puffco-peak` as an **Integration**.
3. Download **Puffco Peak**, then restart Home Assistant.

### Manual

Copy `custom_components/puffco_peak` into your Home Assistant `config/custom_components`
directory and restart.

## Set up

1. Put the Peak in pairing mode (hold the button until the logo glows blue).
2. Home Assistant should discover it automatically (**Settings, Devices &
   Services**). If not, add **Puffco Peak** manually and pick it from the list.
3. On the first connect the host bonds with the device. If setup fails the first
   time, make sure the Peak is still in pairing mode and let Home Assistant
   retry.

### If bonding does not complete

The integration bonds by itself on the first connect, Home Assistant OS
included. BlueZ won't pair without a pairing agent, so while bonding the
integration registers a temporary one. If bonding still fails, pair the device
once from the Home Assistant host shell, then set the integration up again:

```bash
bluetoothctl
power on
remove AA:BB:CC:DD:EE:FF   # only if it was paired before
scan on          # wait for the Peak to appear, note its MAC
pair AA:BB:CC:DD:EE:FF
trust AA:BB:CC:DD:EE:FF
scan off
exit
```

Once the device is bonded, later reconnects do not need pairing mode.

## Entities

**Control**

| Entity | Notes |
|---|---|
| Climate | target temperature, heating/idle, the four profiles as presets, on starts the selected profile and off stops |
| Start / Stop / Add temperature / Add time / Power off | buttons |
| Heat profile | pick the active profile |
| Stealth mode | switch |
| Lantern | the mood light, on/off and color |
| Profile 1-4 temperature / duration | editable per profile |
| Profile 1-4 boost temperature / boost time | editable per profile, disabled by default |
| Profile 1-4 name | rename a profile |
| LED brightness | device light brightness |

**Read-only**

| Entity | Notes |
|---|---|
| Heater temperature | live heater reading |
| Target temperature | commanded temperature for the active cycle |
| Operating state | off, idle, preheating, ready, and so on |
| Battery | charge percentage |
| Charge state / Charge source | charging status and how it is powered |
| Chamber | the chamber fitted: Classic, XL, 3D, and so on |
| Dabs remaining | the device's own estimate |
| Dabs per day | the device's own average |
| Total heat cycles | diagnostic |
| Total heating time | diagnostic; lifetime time spent heating |
| Battery voltage / temperature | diagnostic, disabled by default |
| Battery current | diagnostic, disabled by default; positive while charging, negative while discharging |
| Heater power | diagnostic, disabled by default |

**Insights**

Usage stats, some like those in the Puffco app, kept by Home Assistant from the
Peak's own heat-cycle counter. They survive restarts, stay available while the
Peak is out of range, and on first setup are rebuilt from whatever history the
recorder already has for this Peak.

| Entity | Notes |
|---|---|
| Dabs today | resets at midnight |
| Dab streak | days in a row with at least one dab; it holds until a whole day passes without one |
| Best dab streak | the longest streak logged |
| Top dab hour | the hour of the day you dab most; its `dabs_by_hour` attribute has the count for each hour, 0 to 23, for charting |
| Most-used profile | the heat profile most sessions ran on |
| Last dab | when the last dab was logged |
| Average dab temperature | heat-cycle temperature, over the last 100 dabs |
| Average dab duration | the heat cycle after preheat, as the Puffco app's Avg Duration times it, over the last 100 dabs |

The log keeps a record of each dab for two years, so new stats can be worked out
from everything already logged; the best streak is kept beyond that. For each
session seen from start to end, the record also holds its preheat time,
duration, temperature, profile, boosts, peak heater temperature, battery at start
and end, chamber, and whether the Peak was on power. Dabs are counted the way the
Peak counts them, so a cycle canceled during preheat isn't a dab, and one cut
short after preheat is, with its shorter duration.

The log is kept if the Peak is removed from Home Assistant, so deleting and
re-adding it (as in the bonding steps above) doesn't lose any history. To clear
it, delete `.storage/puffco_peak.insights.<address>` from the configuration
folder while Home Assistant is stopped, where `<address>` is the Peak's
Bluetooth address in lowercase without colons.

The Bluetooth link to a Peak drops now and then. Dabs taken while it is down are
still counted when it reconnects, because the device keeps counting; they are
logged at the time they're seen, and only sessions watched start to finish add
to the averages.

Setting a climate target temperature edits the selected profile's stored
temperature; the device heats to a profile, it has no separate live setpoint.
The integration polls quickly while the device is preheating or active and
slowly the rest of the time.

## Example dashboard

[`examples/dashboard.yaml`](examples/dashboard.yaml) is a ready-made Lovelace
dashboard that uses only built-in cards: a thermostat, start/stop and boost
buttons, the profile selector, stealth, the lantern, status sensors, and
per-profile editing. Replace the `puffco_peak` entity prefix with your device's
slug, then paste it into a dashboard's raw configuration editor.

## Credits

Protocol groundwork:
[puffco-lorax-decode](https://github.com/magikh0e/puffco-lorax-decode),
[puffco-peak-control](https://github.com/magikh0e/puffco-peak-control),
[austenstone/puffco-mcp](https://github.com/austenstone/puffco-mcp), and
[Fr0st3h's write-up](https://github.com/Fr0st3h/Puffco-Reverse-Engineering-Writeup).

## License

GPL-3.0. See [LICENSE](LICENSE).
