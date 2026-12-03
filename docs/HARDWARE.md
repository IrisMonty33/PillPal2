# Hardware guide – wiring and first power-up

Everything is driven by the **Raspberry Pi 5**. There is no Arduino. The five servos plug into a **PCA9685 servo
board**, which the Pi controls over the same two I2C wires as the sensors.

```
                         ┌────────────── Raspberry Pi 5 ──────────────┐
 5 break beams   ───────▶┤ GPIO pins                    I2C wires     ├──▶ PCA9685 ── 5 servos (FS90R)
 buzzer, vibration ◀─────┤ (one wire each)              (SDA + SCL,   ├──▶ NAU7802 ── load cell   (scale)
                         │                               shared)      ├──▶ MAX32664 + MAX30101   (heart rate, oxygen)
                         │                                            ├──▶ MLX90632              (skin temperature, infrared)
                         │                              Bluetooth     ├ ⌁  A&D UA-651BLE         (blood pressure cuff)
 Touch Display 2 ◀───────┤ DSI ribbon                                 │
                         └────────────────────────────────────────────┘
```

> **Honest status:** the code for every part below was written from the manufacturers' documentation and
> reference drivers and is tested against *pretend* parts (see [What is tested](#what-is-tested-and-what-is-not)).
> None of it has run on the real parts yet. Bring the parts up **one at a time** with the commands in
> [First power-up](#first-power-up-one-part-at-a-time) – each one tells you plainly whether that part works.

## Wiring table

Pin numbers are in two forms: **GPIO** (what `config.json` uses) and the **physical pin** on the 40-pin header
(pin 1 is the corner pin nearest the SD card; odd pins on the inside row). If you wire something to a different
pin, change the number in `station/config.json` under `"pins"` – nothing else.

| Part | Its wire | Pi GPIO | Physical pin | Notes |
|---|---|---|---|---|
| Break beam receiver, slot 1 | signal (white) | GPIO 17 | 11 | |
| Break beam receiver, slot 2 | signal | GPIO 27 | 13 | |
| Break beam receiver, slot 3 | signal | GPIO 22 | 15 | |
| Break beam receiver, slot 4 | signal | GPIO 23 | 16 | |
| Break beam receiver, slot 5 | signal | GPIO 24 | 18 | |
| Piezo buzzer(s) PS1240 | one leg (other leg to ground) | GPIO 18 | 12 | two buzzers: both on this pin, or list a second pin in `"buzzers"` |
| Vibration motor | transistor's input | GPIO 25 | 22 | **through a transistor**, never straight from the pin |
| MAX32664 (finger sensor) | RESET / RST | GPIO 20 | 38 | |
| MAX32664 (finger sensor) | MFIO | GPIO 21 | 40 | |
| PCA9685, NAU7802, MAX32664, MLX90632 | SDA | GPIO 2 | 3 | all four share these two wires |
| PCA9685, NAU7802, MAX32664, MLX90632 | SCL | GPIO 3 | 5 | |
| PCA9685 (its **VCC** pin), NAU7802, MAX32664, MLX90632 | power | 3.3 V | 1 or 17 | **3.3 V, not 5 V** |
| everything | ground | GND | 9, 14, 20, 25, 30, 34 or 39 | |

The servos are not in this table: no servo wire goes to the Pi any more. (GPIO 5, 6, 13, 19 and 26, which carried
the servo signals in the first version, are free.)

### The servo board (PCA9685)

| On the board | Goes to | Notes |
|---|---|---|
| SDA, SCL | Pi GPIO 2 (pin 3), GPIO 3 (pin 5) | the same two wires as the sensor boards |
| VCC | Pi 3.3 V (pin 1 or 17) | powers the chip only. **3.3 V, not 5 V** (rule 3 below) |
| GND | a Pi ground pin | |
| V+ and GND on the screw terminal | UBEC +5 V and UBEC ground | powers the servos (rule 1 below). Nothing on the Pi connects to V+ |
| OE | nothing | leave it unconnected |
| Output **0** | servo, slot 1 | follow the board's labels: brown/black wire on GND, red on V+, orange/yellow on PWM |
| Output **1** | servo, slot 2 | |
| Output **2** | servo, slot 3 | |
| Output **3** | servo, slot 4 | |
| Output **4** | servo, slot 5 | |

A servo in a different output? List the outputs in slot order in `station/config.json` under `"motor"` → `"channels"`
(default `[0, 1, 2, 3, 4]`). The board answers at I2C address `0x40` unless its address pads have been soldered – then
put its address under `"i2c"` → `"servos"`.

### Power – the four rules

1. **Servos get their 5 V from the UBEC, not from the Pi.** UBEC +5 V → the servo board's **V+** screw terminal,
   UBEC ground → the terminal's **GND**; the board passes that power on to every servo plug.
   A stalled servo pulls far more current than the Pi's pins can give.
2. **Join the grounds.** The servo board's GND pin must also connect to a Pi ground pin (the board joins it to the
   UBEC ground), or the Pi and the board cannot understand each other.
3. **The four I2C boards run on 3.3 V (pin 1)** – on the servo board that is the **VCC** pin, not V+. Many breakout
   boards pull the SDA/SCL wires up to whatever voltage they are powered from; 5 V on those wires can damage the Pi.
4. **The vibration motor needs a transistor** (for example a 2N2222 with a 1 kΩ resistor on its base and a diode
   across the motor). The pin only switches the transistor.

Break beams: power the emitter and the receiver (red = power, black = ground) from 3.3 V. The receiver's signal wire
needs no resistor – the Pi's built-in pull-up is switched on by the software.

Load cell → NAU7802: red = E+, black = E−, white = A−, green = A+ (the usual colours; check your board's labels).
If the weight goes *down* when you add weight, nothing needs rewiring – the calibration takes care of the sign.

The Touch Display 2 takes its power from the Pi's 5 V and ground pins (2/4 and 6) with its own lead; leave those to it.

## First power-up, one part at a time

On the Pi, once (it installs the packages, switches on I2C and Bluetooth, and starts the station at boot):

```bash
cd ~/station
bash scripts/install.sh
nano config.json              # set "api_url" (the line "npm start" prints on the laptop)
```

Then stop the station so the test commands can use the pins, and go down this list. **Stop at the first line that
fails** and fix that before moving on.

```bash
sudo systemctl stop pillpal-station
cd ~/station
```

| # | Command | What you should see | If not |
|---|---|---|---|
| 1 | `python3 -m station.tools i2c` | five lines: `0x2A NAU7802`, `0x3A MLX90632` (`0x3B` on some boards), `0x40 PCA9685`, `0x55 MAX32664`, and `0x70 PCA9685 again` (the servo board answers on two addresses) | A missing line = that board's power, ground, SDA or SCL. `0x57` instead of `0x55` means the finger sensor is a bare MAX30101 without the MAX32664 hub – tell Alan, the driver is for the hub. The temperature sensor needs no setting: the station looks for an MLX90632 at `0x3A` and `0x3B` and for a MAX30205 at `0x48` by itself. Only a MAX30205 at another address (0x49…0x4F) has to be put under `"i2c"` → `"temperature"`. |
| 2 | `python3 -m station.tools motor 1` (then 2…5) | that slot's servo turns for one second, then stops completely | `was not found`: the servo board's four wires to the Pi (step 1). Nothing moves: the UBEC on the board's screw terminal (rule 1), or the servo's plug is the wrong way round. Nothing moves or another slot's servo turns: the plug sits in a different output than `"motor"` → `"channels"` says. Wrong way round: set that slot to `true` in `"motor"` → `"reverse"`. Creeps when it should be still: it should not (the pulses stop entirely) – check the wiring. |
| 3 | `python3 -m station.tools beams` | each slot shows `clear 0`; pass a finger through a beam and it flips to `BLOCKED` and its count goes up by one | All `BLOCKED` at rest: the emitter is not lit/aimed, or your receivers work the other way round → `"beam_active_low": false`. Counts by 2 per pass: raise `"min_gap_ms"`. |
| 4 | `python3 -m station.tools dispense 1` (load a few pills first) | `Done: the break beam counted 1 pill(s).` | `no pill detected (jam or empty)`: the pill did not pass the beam – mechanics, direction, or `"speed"`. Counted 2: slow it down (`"speed": 0.3`). |
| 5 | `python3 -m station.tools buzz` | two seconds of beeping and buzzing | Clicks instead of a tone: fine for a test, try `"buzzer_hz": 2000`. Silence: buzzer between its GPIO pin and ground. |
| 6 | `python3 -m station.tools scale tare` then `python3 -m station.tools scale calibrate 100` | follow the prompts (empty tray, then a known weight – a 100 g weight, or anything you have weighed on a kitchen scale) | `was not found`: wiring. `hardly changed`: the load cell's four wires. |
| 7 | `python3 -m station.tools scale` | the weight in grams, steady, changing when you add something | Jumps around: mechanical – the load cell must be fixed at one end and loaded at the other. |
| 8 | `python3 -m station.tools finger` | after a few seconds with a fingertip on the sensor: `status 3`, confidence rising to 80–100, a plausible heart rate and 95–100 % oxygen | `started in mode 0x08`: MFIO or RESET wire. Always `status 0`: finger must cover the sensor window; shade it from bright light. |
| 9 | `python3 -m station.tools temp` | two numbers per line. The first is what the sensor is looking at: about room temperature with nothing in front of it, around 28–35 °C a second or two after a fingertip comes to rest on it. The second (`the sensor itself`) stays near room temperature | `was not found`: wiring (step 1). `is not an MLX90632`: another chip answers at its address. `not measuring` or `cannot be a temperature`: switch the sensor's power off and on, then tell Alan what the line says. The first number hardly moves with a finger on it: something covers the sensor's window. |
| 10 | `python3 -m station.tools cuff pair` | hold the cuff's START button until it shows **Pr** → `Blood pressure cuff paired` | See [The cuff](#the-blood-pressure-cuff). |
| 11 | `python3 -m station.tools cuff listen` | take a measurement; when the cuff finishes: `READING 118/76 mmHg pulse 70 …` | See [The cuff](#the-blood-pressure-cuff). |
| 12 | `python3 -m station.tools check` | every line says `OK` | The line that does not says why. |

Then start the station again: `sudo systemctl start pillpal-station` (or reboot).

**Not everything is wired yet?** Switch single parts off (or back to pretend) in `config.json` so the rest can run:

```json
"hardware": "pi",
"devices": { "blood_pressure": "off", "scale": "simulator" }
```

Parts: `motors`, `scale`, `pulse_oximeter`, `skin_temperature`, `blood_pressure`. Values: `"pi"`, `"simulator"`, `"off"`.
A part set to `"pi"` that does not work is **never** silently replaced by a pretend one: the touchscreen shows a red
bar for the motors, the vitals card says which sensor is not answering, and a dose that cannot be released is reported
to the app and caregivers as failed.

## How dispensing works (and the settings for it)

At the scheduled time the station dispenses **by itself** (`"auto_dispense": true`), beeps, and shows
**"Your pills are ready – I took them"** until someone taps it, beeping again every `alert_repeat_minutes`.

For each pill it turns that slot's servo until the break beam sees a pill fall, then stops at once:

| Setting (`"motor"` in config.json) | Default | Meaning |
|---|---|---|
| `channels` | `[0, 1, 2, 3, 4]` | which output of the servo board the servo of slot 1…5 is plugged into |
| `mechanism` | `"spin"` | `"spin"`: keep turning until the beam has counted the pills. `"gate"`: open – wait – close, once per pill (for an iris or trapdoor: `gate_open_seconds`, `gate_hold_seconds`, `gate_close_seconds`) |
| `speed` | `0.5` | 0.1 (slow) … 1.0 (fast) |
| `reverse` | all `false` | per slot: `true` turns that servo the other way |
| `jam_retries` | `1` | after `dispense_timeout_seconds` (8 s) with no pill: back up briefly and try again this many times, then report a jam |
| `min_gap_ms` | `60` | two beam breaks closer than this count as one pill |
| `beam_active_low` | `true` | the receiver pulls its wire low while blocked (Adafruit-style). `false` for the opposite |

If more pills fall than were asked for, the count is still reported truthfully and the screen says
"Check the tray: 2 came out, 1 expected".

The servo board keeps repeating the last pulse it was given **by itself** – it does not need the Pi to keep a servo
turning. So the station switches every output off when it starts and when it stops: `systemctl stop` or `restart`
does not leave a servo turning. If the program is killed outright in the middle of a dispense, that servo keeps
turning until the service has started again by itself, a few seconds later (any `station.tools` command stops it too).

The scale reading before and after every dispense is saved with the dose (`weightBeforeGrams` / `weightAfterGrams`
in the database) as a second check. The code assumes the load cell sits under the **tray the pills fall into**.

Things only the real mechanism can answer – please tell Alan so the code can follow:
* Does one continuous turn release pills one at a time (→ `"spin"`), or does the servo open and close a valve (→ `"gate"`)?
* If pills from an earlier dose are still in the tray when the next dose drops, the station does not know.
  Turn on "Ask me to confirm each dose was taken" in the app (Settings) so an unconfirmed dose is reported as missed.

## Vitals

| Reading | Part | How it is taken |
|---|---|---|
| Heart rate, blood oxygen | MAX30101 + MAX32664 | "Check vitals" → rest a fingertip on the sensor for about 10–20 s. The station waits for 20 good samples (confidence ≥ 80) and saves the median. |
| Skin temperature | MLX90632 (infrared) | measured during the same step, so **mount it right beside the finger sensor** where another finger of the same hand rests on its window. It reads the heat coming off whatever is in front of it, once a second, and the last three readings are averaged. Below 27 °C it is treated as "nobody is there" and nothing is saved. |
| Blood pressure, pulse | A&D UA-651BLE | press START on the cuff. When it finishes, the reading travels to the Pi by Bluetooth on its own – during "Check vitals" or at any other time. |

Every reading goes to the server (`POST /device/vitals`) → the database → the phone app (Home and Reports), and the
touchscreen's Vitals card shows the latest of each. Out-of-range readings are marked red on the touchscreen and the
server alerts the user and caregivers. Without a connection, readings wait on the Pi and are sent later.

**Skin temperature is not body temperature.** A fingertip is normally 5–10 °C cooler than a thermometer under the
tongue, and it changes with the room. That is why it is labelled "skin" everywhere and only a clearly hot reading
(38 °C or more) raises an alert.

**The MLX90632 sees, it does not feel.** It measures whatever is in front of its window – a fingertip, or with
nothing there the ceiling – so keep the window clean and uncovered, and do not mount it where a lamp or sunlight
shines into it. Its datasheet describes it as a non-contact sensor that is most accurate once its own temperature
has settled, so a reading taken the moment a warm hand arrives can be a little off. (A MAX30205 contact sensor at
`0x48`, which the first version was written for, still works: the station uses whichever of the two it finds.)

### The blood pressure cuff

* **Pair once:** on the touchscreen tap **Pair cuff** (Vitals card), or run `python3 -m station.tools cuff pair`.
  Then hold the cuff's START button until the display shows **Pr**. The Pi remembers this one cuff
  (`~/.pillpal/cuff.json`) and ignores every other cuff nearby – useful in a lab full of them.
* **After that:** nothing to do. The Pi listens all the time; the cuff connects for a few seconds after each measurement.
* Readings the cuff took while the Pi was off are stored in the cuff and arrive with the next measurement, with their
  own times. The same reading is never saved twice.
* "The cuff refused the connection. Pair it again." → the cuff or the Pi lost the pairing: pair again.
* A dialog on the Pi's desktop asking to confirm pairing → accept it (a keyboard/mouse helps the first time).
* Pairing by hand, if all else fails: `bluetoothctl`, then `scan on`, wait for `A&D_UA-651BLE_…`, `pair <address>`,
  `trust <address>`, `quit`. Then put `{"address": "<address>", "name": "cuff", "seen": []}` in `~/.pillpal/cuff.json`.
* Start over: `python3 -m station.tools cuff forget`.

## What is tested, and what is not

Run the station's tests any time with `npm run test:station` (laptop) or `python3 -m unittest discover -s tests -t .`
(in the `station` folder, also on the Pi). They need no hardware.

| Piece | Tested how | Still to prove on the real part |
|---|---|---|
| Dose flow (auto-dispense, "I took them", jams, time-outs, offline) | unit tests + end-to-end against the real server with pretend parts | – |
| Vitals flow, saving to the database, alerts, touchscreen screens | unit tests + end-to-end against the real server with pretend sensors | – |
| Servos, break-beam counting, buzzer tone, jam retries | unit tests on gpiozero's pretend pins and a pretend servo board that follows the PCA9685 datasheet | the real servo board's start-up; that the mechanism really releases one pill per count; servo speed and direction |
| NAU7802 scale | unit tests against a pretend chip that follows the datasheet | the real chip's start-up; calibration with a real weight |
| MAX32664 finger sensor | unit tests against a pretend hub using the documented commands | the real hub's timing; which firmware your board carries |
| MLX90632 temperature | unit tests against a pretend chip that follows the datasheet; the sums are checked against the worked example in the datasheet and the examples in Melexis's own driver | the real chip: that it answers the way the datasheet says, its timing, and what a fingertip on its window reads |
| MAX30205 temperature | unit test of the conversion | – (two-byte read; very little to go wrong) |
| A&D cuff: decoding the readings | unit tests with byte-exact examples | – |
| A&D cuff: the Bluetooth conversation (pairing, receiving) | unit tests against a pretend cuff and Bluetooth library | the real cuff and the Pi's Bluetooth: pairing prompt, timing |

When a real part behaves differently from its pretend twin, the fix belongs in one file:
`station/station/pi_gpio.py` (pins), `pi_i2c.py` (the four I2C chips, servo board included) or `cuff.py` (Bluetooth).
