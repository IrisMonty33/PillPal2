"""Station settings, read from config.json (copy config.example.json and edit it)."""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PILLPAL_DATA", "~/.pillpal")).expanduser()

# The parts of the station that can each be real ("pi"), pretend ("simulator") or not fitted ("off").
PARTS = ("motors", "scale", "pulse_oximeter", "skin_temperature", "blood_pressure")
MODES = ("simulator", "pi", "off")

# Which Raspberry Pi pin each wire goes to. These are GPIO numbers ("BCM"), not the physical
# pin positions - docs/HARDWARE.md has the table with both. Change them here (in config.json,
# under "pins") if you wire things differently.
# The servos are not in this list: they plug into the PCA9685 servo board ("channels" below).
DEFAULT_PINS = {
    "beams": [17, 27, 22, 23, 24],  # break-beam receiver for slot 1, 2, 3, 4, 5
    "buzzers": [12],  # one or two piezo buzzers
    "vibration": 25,  # vibration motor (through a transistor!). null = not fitted
    "pulse_reset": 20,  # MAX32664 RESET pin
    "pulse_mfio": 21,  # MAX32664 MFIO pin
    "solenoid": 18,    # Solenoid pin 16
    "pulse_reset": 4,  # MAX32664 RESET pin
    "pulse_mfio": 5,  # MAX32664 MFIO pin
}

DEFAULT_MOTOR = {
    # Which output of the PCA9685 servo board (numbered 0-15 on the board) the servo for slot 1, 2, 3, 4, 5 is plugged into.
    "channels": [4, 0, 3, 2, 1],
    # "spin": turn the servo until the break beam has counted the pills (default).
    # "gate": open - wait - close, once per pill (for an iris / trapdoor mechanism).
    "mechanism": "spin",
    "speed": 0.5,  # 0.1 (slow) .. 1.0 (full speed)
    "reverse": [False, False, False, False, False],  # true = that slot's servo turns the other way
    "jam_retries": 1,  # how many times to wiggle backwards and try again before giving up
    "min_gap_ms": 60,  # two beam breaks closer together than this count as one pill
    "beam_active_low": True,  # the receiver pulls its wire LOW while the beam is blocked (Adafruit style)
    "gate_open_seconds": 0.35,
    "gate_hold_seconds": 1.0,
    "gate_close_seconds": 0.35,
    "solenoid_seconds": 1.5,
}

DEFAULT_I2C = {
    "bus": 1,  # /dev/i2c-1 = GPIO2 (SDA) and GPIO3 (SCL)
    "servos": "0x40",  # PCA9685 servo board (0x40 unless its address pads have been soldered)
    "scale": "0x2A",  # NAU7802
    "pulse": "0x55",  # MAX32664
    # MLX90632 infrared sensor: 0x3A, or 0x3B on some boards - the station looks at both, and for a MAX30205 at 0x48.
    # Only a sensor somewhere else (a MAX30205 at 0x49-0x4F) has to be written here.
    "temperature": "0x3A",
}


@dataclass
class Config:
    # Where the PillPal server is, e.g. http://192.168.1.20:4000/api/v1 or https://xxx.onrender.com/api/v1
    api_url: str = "http://localhost:4000/api/v1"
    # Must match DEVICE_PROVISIONING_KEY in the server's .env (only used on first registration)
    provisioning_key: str = "pillpal-provisioning-dev"

    # "simulator" = no hardware, everything is pretend (laptop).  "pi" = the real parts on the Raspberry Pi.
    hardware: str = "simulator"
    # Override single parts while you build, e.g. {"blood_pressure": "simulator", "scale": "off"}.
    # Parts: motors, scale, pulse_oximeter, skin_temperature, blood_pressure.
    devices: dict = field(default_factory=dict)

    # The touchscreen page is served on http://localhost:<local_port>
    local_port: int = 8080
    sync_seconds: int = 30
    # True:  drop the pills by itself at the scheduled time, then beep until someone taps "I took them".
    # False: beep and wait for someone to tap "Dispense".
    auto_dispense: bool = True
    # Beep again every N minutes while a dose is waiting.
    alert_repeat_minutes: int = 5
    # Give up on a pill if the break beam has not seen it after this long.
    dispense_timeout_seconds: int = 8

    pins: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_PINS))
    motor: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_MOTOR))
    i2c: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_I2C))
    buzzer_hz: int = 4000  # the PS1240 piezo is loudest around 4 kHz

    @property
    def base_url(self) -> str:
        return self.api_url.rstrip("/")

    def mode(self, part: str) -> str:
        """'simulator', 'pi' or 'off' for one part of the station."""
        return _clean_mode(self.devices.get(part, self.hardware), part)

    def address(self, key: str) -> int:
        """An I2C address from the "i2c" section; accepts 42, "42" or "0x2A"."""
        value = self.i2c[key]
        return int(value, 0) if isinstance(value, str) else int(value)


def _clean_mode(value: object, where: str) -> str:
    mode = str(value).strip().lower()
    if mode in ("gpio", "real", "raspberrypi", "raspberry-pi"):  # "gpio" was the name in the first version
        mode = "pi"
    if mode in ("sim", "simulated"):
        mode = "simulator"
    if mode == "arduino":
        raise SystemExit(
            'config.json: "arduino" is no longer a hardware choice - PillPal drives everything straight from the '
            'Raspberry Pi. Use "hardware": "pi" (or "simulator" on a laptop).'
        )
    if mode not in MODES:
        raise SystemExit(f'config.json: "{value}" is not valid for {where}. Use one of: {", ".join(MODES)}.')
    return mode


def load_config() -> Config:
    path = Path(os.environ.get("PILLPAL_CONFIG", PROJECT_DIR / "config.json"))
    cfg = Config()
    if path.exists():
        try:
            raw = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            raise SystemExit(f"{path} is not valid JSON ({e}). Check for a missing comma or quote.") from None
        known = {f.name: f for f in fields(Config)}
        for key, value in raw.items():
            if key not in known:
                continue  # old or misspelled settings are ignored
            if isinstance(getattr(cfg, key), dict):
                if not isinstance(value, dict):
                    raise SystemExit(f'{path}: "{key}" must be a {{...}} block.')
                getattr(cfg, key).update(value)  # keep the defaults for anything not mentioned
            else:
                setattr(cfg, key, value)
    # Environment variables win (handy for quick tests): PILLPAL_API_URL, PILLPAL_HARDWARE, PILLPAL_AUTO_DISPENSE...
    for f in fields(Config):
        env = os.environ.get(f"PILLPAL_{f.name.upper()}")
        if env is None:
            continue
        if isinstance(getattr(cfg, f.name), dict):  # e.g. PILLPAL_DEVICES='{"scale": "off"}'
            getattr(cfg, f.name).update(json.loads(env))
        elif f.type in ("bool", bool):
            setattr(cfg, f.name, env.lower() in ("1", "true", "yes"))
        elif f.type in ("int", int):
            setattr(cfg, f.name, int(env))
        else:
            setattr(cfg, f.name, env)

    cfg.hardware = _clean_mode(cfg.hardware, '"hardware"')
    for part in cfg.devices:
        if part not in PARTS:
            raise SystemExit(f'config.json: "devices" has an unknown part "{part}". Parts are: {", ".join(PARTS)}.')
        cfg.mode(part)  # validates the value
    if cfg.pins.pop("servos", None) is not None:  # a config.json from when the servos were wired straight to the Pi
        print('config.json: "pins" -> "servos" is no longer used - you can delete that line. The servos plug into the '
              'PCA9685 servo board now; which output each one is on is set in "motor" -> "channels".')
    if len(cfg.pins.get("beams") or []) != 5:
        raise SystemExit('config.json: "pins" -> "beams" needs exactly 5 pin numbers (one per slot).')
    channels = cfg.motor.get("channels")
    if not (isinstance(channels, list) and len(channels) == 5 and all(isinstance(c, int) and 0 <= c <= 15 for c in channels) and len(set(channels)) == 5):
        raise SystemExit('config.json: "motor" -> "channels" needs exactly 5 different outputs of the servo board, each 0 to 15 (one per slot).')
    if isinstance(cfg.pins.get("buzzers"), int):
        cfg.pins["buzzers"] = [cfg.pins["buzzers"]]
    if cfg.motor.get("mechanism") not in ("spin", "gate"):
        raise SystemExit('config.json: "motor" -> "mechanism" must be "spin" or "gate".')
    if isinstance(cfg.motor.get("reverse"), bool):
        cfg.motor["reverse"] = [cfg.motor["reverse"]] * 5

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return cfg
