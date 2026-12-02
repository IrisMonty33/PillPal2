# PillPal station (Raspberry Pi 5 + 7" touchscreen)

The program that runs on the dispenser itself. It connects to the PillPal server, shows the touchscreen
(landscape, 1280×720, Raspberry Pi Touch Display 2), drops the pills at the scheduled time, takes vitals, and
reports everything back so the phone app and caregivers stay up to date.

```
 PillPal server  ◀── sync every 30 s ──▶  station (Python, this folder)  ──▶  5 servos (on a PCA9685 board) + break beams, buzzer, vibration
 (api/)                                        │        │                      scale (NAU7802 + load cell)
                                               │        └── vitals ──────────▶ finger sensor (MAX30101 + MAX32664)
                                               ▼                               skin temperature (MLX90632, infrared)
                                   touchscreen page (Chromium full-screen)     blood pressure cuff (A&D UA-651BLE, Bluetooth)
```

Everything is driven by the Pi – there is no Arduino (the servos plug into a PCA9685 servo board on the Pi's I2C
wires). Wiring tables and first power-up:
**[docs/HARDWARE.md](../docs/HARDWARE.md)**.

## What the touchscreen does

| Screen | When |
|---|---|
| **Pairing** – big 6-character code | Until someone enters the code in the app (Settings → Pair a dispenser) |
| **Home** – next dose + countdown, today's doses, pill level of all 5 slots, latest vitals | Normal |
| **Dispensing → "Your pills are ready" → I took them** | At the scheduled time, by itself (auto-dispense). Beeps again every 5 min until someone taps |
| **Something went wrong** – which slot failed, **Try again** / **Close** | Jam or empty slot (the server alerts the user + caregivers) |
| **Check vitals** – finger sensor → blood pressure → results | Tap the button on the Vitals card. Readings out of range are shown in red |
| **Pair cuff** | Once, for the blood pressure cuff |
| Tap a slot → "Dispense 1 now?" | Extra / late dose |
| Yellow bar: offline · Red bar: the motors are not working | Keeps dispensing from the saved schedule and sends reports later |

Commands from the app (Dispense now, Find it/beep, zero the scale) run within ~30 seconds.

## Try it on your laptop first (no Pi, no hardware)

Needs Python 3.9+ (`python3 --version`) and the PillPal server running. From the project folder:

```bash
npm start              # server + this program + phone app
npm run station        # or only this program (the server must already be running)
```

Open **http://localhost:8080** in Chrome (set the window to about 1280×720, or press F11).
On a laptop everything is pretend (`"hardware": "simulator"`): motors, scale, finger sensor, temperature and cuff.

* A new station shows a **pairing code** – pair it in the app and the home screen appears.
* **Dose:** add a dose time 1–2 minutes from now (for a medication that is in a slot) and watch it dispense.
* **Vitals:** tap **Check vitals**. The pretend finger "arrives" after 2 s and the pretend cuff reading after 6 s.

| Try this | Start the station with |
|---|---|
| a jammed slot 3 | `PILLPAL_SIM_JAM=3 npm run station` |
| readings out of range (alerts on the phone) | `PILLPAL_SIM_VITALS=alert npm run station` |
| the cuff pairing screens | `PILLPAL_SIM_CUFF_UNPAIRED=1 npm run station` |
| "no finger detected" | `PILLPAL_SIM_NO_FINGER=1 npm run station` |
| wait for a tap instead of dispensing by itself | `PILLPAL_AUTO_DISPENSE=false npm run station` |

## Install on the Raspberry Pi

1. Raspberry Pi OS (64-bit, with desktop – the current one is based on Debian 13 "trixie") on the SD card,
   connected to Wi-Fi, screen rotated to landscape (Preferences → Screen Configuration → right-click the display → Orientation).
2. Copy **this `station` folder** to the Pi's home folder (USB stick, or `git clone` the team repo). It is
   self-contained; the Pi does not need the `api` or `app` folders.
3. In a terminal on the Pi:
   ```bash
   cd ~/station
   bash scripts/install.sh       # packages, I2C, Bluetooth, start at boot, full-screen page
   nano config.json              # set api_url to the server, e.g. http://192.168.1.20:4000/api/v1
   ```
4. Wire and check the parts one by one: **[docs/HARDWARE.md](../docs/HARDWARE.md)** (`python3 -m station.tools check`).
5. `sudo reboot` – the touchscreen opens full-screen by itself and shows the pairing code.

**Updating a Pi that ran the earlier version:** copy the new `station` folder over the old one and run
`bash scripts/install.sh` again. Your old `config.json` keeps working, but open it and set `"hardware": "pi"` and
`"auto_dispense": true` (or delete it – the installer then creates a fresh one – and set `api_url` again).
The pairing with the app (`~/.pillpal`) is kept.

| What | Command |
|---|---|
| Is it running? | `systemctl status pillpal-station` |
| Live log (sync, dispenses, vitals, errors) | `journalctl -u pillpal-station -f` |
| Restart after changing config/code | `sudo systemctl restart pillpal-station` |
| Try one part (stop the station first) | `python3 -m station.tools check` – all commands: `python3 -m station.tools -h` |
| Leave the full-screen page | plug in a keyboard and press **Alt+F4** |
| Pair with a different account | In the app: Settings → your dispenser → **Unpair**. The touchscreen then shows a new code |
| Wipe everything the station remembers | `rm -r ~/.pillpal && sudo systemctl restart pillpal-station` (also forgets the scale calibration and the paired cuff) |

## config.json

| Key | Meaning |
|---|---|
| `api_url` | The PillPal server, ending in `/api/v1`. Laptop on the same Wi-Fi: `http://<laptop-ip>:4000/api/v1` |
| `provisioning_key` | Must equal `DEVICE_PROVISIONING_KEY` in the server's `.env` |
| `hardware` | `"simulator"` (laptop: everything pretend) or `"pi"` (the real parts) |
| `devices` | Override single parts: `{"blood_pressure": "off", "scale": "simulator"}`. Parts: `motors`, `scale`, `pulse_oximeter`, `skin_temperature`, `blood_pressure`; values `"pi"`, `"simulator"`, `"off"` |
| `auto_dispense` | `true` = drop the pills at the scheduled time, then wait for "I took them". `false` = beep and wait for a tap on Dispense |
| `alert_repeat_minutes` | Beep again this often while a dose is waiting |
| `dispense_timeout_seconds` | Give up on a pill if it has not passed the break beam in this time |
| `pins` | Which GPIO pin each wire is on (`beams`, `buzzers`, `vibration`, `pulse_reset`, `pulse_mfio`) |
| `motor` | `channels` (which output of the servo board each slot's servo is plugged into), `mechanism` (`spin`/`gate`), `speed`, `reverse`, `jam_retries`, … – see docs/HARDWARE.md |
| `i2c` | Bus number and the chips' addresses (`servos` 0x40, `scale` 0x2A, `pulse` 0x55, `temperature` 0x3A). The temperature sensor is also looked for at 0x3B (MLX90632) and 0x48 (MAX30205), so this one rarely needs changing |
| `buzzer_hz` | Pitch of the beep (4000) |
| `local_port` / `sync_seconds` | Port of the touchscreen page (8080) / how often to sync (30) |

Anything you leave out keeps its default, so a laptop config is just `api_url` + `"hardware": "simulator"`.
`config.pi.example.json` shows every hardware setting.

## Files

```
station/
  __main__.py   starts everything (python3 -m station)
  config.py     reads config.json
  api.py        talks to the server; queues reports while offline
  core.py       the brain: sync loop, "is a dose due?", dispensing, commands from the app, what the screen shows
  vitals.py     the "Check vitals" flow, saving readings, the latest values, out-of-range limits
  hardware.py   one object for all the parts + the pretend versions of each
  pi_gpio.py    real: servos (through the servo board), break beams, buzzer, vibration (gpiozero)
  pi_i2c.py     real: servo board (PCA9685), scale (NAU7802), finger sensor (MAX32664 + MAX30101), temperature (MLX90632 or MAX30205)
  cuff.py       real: A&D UA-651BLE blood pressure cuff over Bluetooth (bleak)
  tools.py      python3 -m station.tools …  try one part at a time
  server.py     serves the touchscreen page + its small JSON API on localhost
kiosk/          the touchscreen page (index.html, style.css, app.js)
tests/          python3 -m unittest discover -s tests -t .     (no hardware needed)
scripts/install.sh      one-time Pi setup      scripts/start-kiosk.sh  opens Chromium full-screen
```

On a laptop the station needs nothing but Python. On the Pi, `install.sh` adds three small system packages
(`python3-gpiozero`, `python3-lgpio`, `python3-bleak`).

Local files the station keeps in `~/.pillpal/`: `device.json` (its key – keep private), `last_sync.json` (schedule
for offline use), `pending_reports.json` (reports waiting to be sent), `handled_doses.json`, `scale.json` (scale
calibration), `cuff.json` (which cuff is paired).
