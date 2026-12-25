# printer-monitor

A small dashboard for a QIDI Q2 (with QIDI Box) and a Bambu Lab H3C. It runs as a Home
Assistant add-on and fits the 960x480 screen of an Echo Show 5 running Android.

**Unofficial.** Not made or supported by QIDI, Bambu Lab, Amazon or Home Assistant. It can
pause and cancel prints and turn on the box dryer. Use it at your own risk.

## What it does

- Live status, temperatures, progress and cameras of both printers.
- Pause, resume and cancel.
- Alerts through Home Assistant and a print history with pictures.
- **Keep-dry** for the QIDI Box: starts the dryer at an upper humidity level and stops it
  at a lower one. The controls are in the Fluidd card of
  [qidi-q2-box-dryer](https://github.com/TinkerOfThings/qidi-q2-box-dryer).
- One password for the dashboard, cameras and print controls.

## Install as a local Home Assistant add-on

1. Copy the `addon` folder to your Home Assistant machine as
   `/addons/printer_monitor` (some SSH add-ons show it as `/local_apps`).
2. In that folder, copy `config.example.json` to `config.json` and fill in your addresses,
   the H3C serial number and its LAN access code. Leave a printer's `ip` empty if you do
   not have it.
3. In the add-on store, check for updates, then install **Printer Monitor**.
4. In the add-on's configuration, set `monitor_password` (use a long one), and `ha_token`
   (a long-lived access token) if you want alerts. Start the add-on.
5. Open `http://<home-assistant>:8099/`.

`config.json` is copied into the add-on's data folder on the first start. Changes made to it
afterwards are not picked up; reinstall the add-on to load it again. The add-on is set up
for `amd64`; add your architecture in `config.yaml` if it is different.

## Security

- Use it on your home network only. Do not forward the port to the internet: it speaks
  plain HTTP, so passwords can be read by anyone who can record your network traffic.
- Without `monitor_password` the dashboard stays locked. If you really want no login, turn on
  `allow_no_password`: anyone on your network can then watch the cameras and cancel prints.
- `ha_token` gives access to your Home Assistant and is sent to `ha_url`. Use a plain
  `http://` address only when Home Assistant runs on the same machine; otherwise use `https://`.
- `/api/keepdry` never asks for the password, because the Fluidd card uses it. Anyone on
  your network can turn keep-dry on or off.
- The H3C access code is only sent to a printer whose certificate comes from Bambu Lab and
  carries your serial number. If the H3C card says "identity check failed", nothing was sent:
  check `serial` and `ip`. After a firmware update, `addon/vendor/bambu/printer.cer` may need
  replacing with the newer file from Bambu Studio (`resources/cert/printer.cer`).

## Kiosk app

`android/` is a small full-screen app that opens the dashboard. Set the address in
`MainActivity.java`, then see `android/build.sh` for what it needs.

## Tests

    python3 -m pytest tests

## Licence

MIT, see [LICENSE](LICENSE). `addon/vendor/` contains
[Eclipse Paho MQTT](https://github.com/eclipse-paho/paho.mqtt.python) under its own licence
(EPL-2.0 or EDL-1.0); its licence files are in that folder. `addon/vendor/bambu/printer.cer`
holds Bambu Lab's public root certificates, copied from
[Bambu Studio](https://github.com/bambulab/BambuStudio); it is not covered by the MIT licence.

Written with AI assistance.
