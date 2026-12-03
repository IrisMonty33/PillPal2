"""
Everything the station can touch in the physical world, behind one object (`Hardware`).

Each part can be real ("pi"), pretend ("simulator") or not fitted ("off") - see "hardware" and
"devices" in config.json:

  motors            5 servos (on a PCA9685 servo board) + 5 break beams       pi_gpio.py + pi_i2c.py
                    + buzzers + vibration motor
  scale             load cell on a NAU7802 amplifier                          pi_i2c.py
  pulse_oximeter    MAX30101 + MAX32664 finger sensor (heart rate, oxygen)    pi_i2c.py
  skin_temperature  MLX90632 (infrared) - or a MAX30205 (contact)             pi_i2c.py
  blood_pressure    A&D UA-651BLE cuff over Bluetooth                         cuff.py

The rest of the station only calls the methods of `Hardware` and never cares which kind it got.
A real part that cannot start is listed in `problems` and fails loudly when it is used - it is
never quietly replaced by a pretend one.
"""
from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .config import DATA_DIR, PARTS, Config


class HardwareError(Exception):
    """A part did not do what it was asked. `counted` = pills the break beam saw before a dispense failed."""

    def __init__(self, message: str, counted: int = 0):
        super().__init__(message)
        self.counted = counted


@dataclass
class PulseSample:
    """One reading from the finger sensor."""

    heart_rate: float  # beats per minute
    confidence: int  # 0-100: how sure the sensor is about the heart rate
    spo2: float  # blood oxygen, percent
    status: int  # 0 nothing on the sensor, 1 something, 2 not a finger, 3 finger detected

    @property
    def finger(self) -> bool:
        return self.status == 3


@dataclass
class BloodPressureReading:
    systolic: int  # the top number, mmHg
    diastolic: int  # the bottom number, mmHg
    pulse: int | None = None
    mean: int | None = None
    taken_at: datetime | None = None  # UTC. None = the cuff did not say when (treat as "just now")
    flags: dict = field(default_factory=dict)  # bodyMoved / cuffLoose / irregularPulse / badPosition


PAIR_HELP = "Hold the START button on the cuff until its display shows “Pr”."

# ============================================================================ pretend parts
SIM_ALERT = os.environ.get("PILLPAL_SIM_VITALS", "").lower() == "alert"  # pretend readings that are out of range


class SimScale:
    def __init__(self) -> None:
        self.grams = 0.0

    def begin(self) -> None:
        pass

    def read_grams(self) -> float | None:
        return round(max(0.0, self.grams + random.uniform(-0.02, 0.02)), 2)

    def tare(self) -> None:
        print("[sim] scale zeroed")
        self.grams = 0.0

    def close(self) -> None:
        pass


class SimMotors:
    """Pretends to dispense. Set PILLPAL_SIM_JAM=3 to make slot 3 'jam' (to see the error screen)."""

    def __init__(self, scale: SimScale | None = None):
        self.scale = scale

    def dispense(self, slot: int, quantity: int, timeout_s: float) -> int:
        print(f"[sim] slot {slot}: dispensing {quantity} pill(s)")
        jam = os.environ.get("PILLPAL_SIM_JAM")
        for i in range(quantity):
            time.sleep(0.6)
            if jam and int(jam) == slot:
                raise HardwareError(f"No pill detected from slot {slot} (jam or empty)", counted=i)
            if self.scale:
                self.scale.grams += 0.35  # a pretend pill lands in the tray
        return quantity

    def test_slot(self, slot: int) -> None:
        print(f"[sim] test slot {slot}")

    def close(self) -> None:
        pass


class SimAlerter:
    def alert(self, seconds: float) -> None:
        print(f"[sim] beep + vibrate {seconds:g}s")

    def close(self) -> None:
        pass


class SimPulseOximeter:
    """
    A pretend finger: it 'arrives' 2 s after start() and the numbers settle a few seconds later.
    Set PILLPAL_SIM_NO_FINGER=1 and the finger never arrives (to see the "try again" screen).
    """

    def __init__(self) -> None:
        self._t0: float | None = None

    def begin(self) -> None:
        pass

    def start(self) -> None:
        self._t0 = time.time()

    def read(self) -> PulseSample | None:
        if self._t0 is None:
            return None
        t = time.time() - self._t0
        if t < 2 or os.environ.get("PILLPAL_SIM_NO_FINGER"):
            return PulseSample(0, 0, 0, 0)
        if t < 4:
            return PulseSample(0, 0, 0, 3)  # finger seen, numbers not ready yet
        heart, oxygen = (128, 87) if SIM_ALERT else (72, 98)
        return PulseSample(heart + random.choice((-1, 0, 0, 1)), min(100, 60 + int((t - 4) * 20)), oxygen, 3)

    def stop(self) -> None:
        self._t0 = None

    def close(self) -> None:
        pass


class SimTemperature:
    name = "simulated"

    def begin(self) -> None:
        pass

    def read_celsius(self) -> float:
        return round((38.4 if SIM_ALERT else 33.2) + random.uniform(-0.1, 0.1), 2)

    def close(self) -> None:
        pass


class SimCuff:
    """
    A pretend blood pressure cuff. It starts out paired (set PILLPAL_SIM_CUFF_UNPAIRED=1 to try the
    pairing screen) and a reading 'arrives' 6 s after the blood pressure step opens.
    """

    def __init__(self) -> None:
        self.paired = not os.environ.get("PILLPAL_SIM_CUFF_UNPAIRED")
        self.pairing = False
        self._on_readings: Callable[[list], None] | None = None
        self._on_event: Callable[[str, str], None] | None = None
        self._timers: list[threading.Timer] = []

    def start(self, on_readings: Callable[[list], None], on_event: Callable[[str, str], None] | None = None) -> None:
        self._on_readings, self._on_event = on_readings, on_event

    def _later(self, seconds: float, fn: Callable[[], None]) -> None:
        timer = threading.Timer(seconds, fn)
        timer.daemon = True
        timer.start()
        self._timers.append(timer)

    def expect_reading(self) -> None:
        def deliver() -> None:
            if not (self.paired and self._on_readings):
                return
            numbers = (186, 122, 104) if SIM_ALERT else (118 + random.randint(0, 6), 76 + random.randint(0, 4), 70)
            self._on_readings([BloodPressureReading(*numbers, taken_at=datetime.now(timezone.utc))])

        self._later(6, deliver)

    def request_pairing(self, seconds: float = 90) -> None:
        self.pairing = True

        def done() -> None:
            if not self.pairing:
                return
            self.pairing, self.paired = False, True
            if self._on_event:
                self._on_event("paired", "Blood pressure cuff paired")

        self._later(4, done)

    def cancel_pairing(self) -> None:
        self.pairing = False

    def forget(self) -> None:
        self.paired = False

    def status(self) -> dict:
        state = "pairing" if self.pairing else "ready" if self.paired else "not_paired"
        return {"state": state, "message": PAIR_HELP if self.pairing else "", "paired": self.paired, "address": "SIMULATED" if self.paired else None}

    def close(self) -> None:
        for timer in self._timers:
            timer.cancel()


class BrokenMotors:
    """Stands in for motors that could not start, so every dispense fails with the real reason."""

    def __init__(self, reason: str):
        self.reason = reason

    def dispense(self, slot: int, quantity: int, timeout_s: float) -> int:
        raise HardwareError(f"The motors are not working: {self.reason}")

    def test_slot(self, slot: int) -> None:
        raise HardwareError(f"The motors are not working: {self.reason}")

    def close(self) -> None:
        pass


# ============================================================================ the one object the station uses
class Hardware:
    def __init__(self) -> None:
        self.modes: dict[str, str] = {part: "off" for part in PARTS}  # part -> simulator | pi | off
        self.problems: dict[str, str] = {}  # part -> why it is not working
        self.motors = None
        self.alerter = None
        self.scale = None
        self.pulse = None
        self.temperature = None
        self.cuff = None
        self._lock = threading.Lock()  # one motor job at a time

    @property
    def name(self) -> str:
        used = {m for m in self.modes.values() if m != "off"}
        return used.pop() if len(used) == 1 else "mixed" if used else "off"

    @property
    def real_motors(self) -> bool:
        return self.modes.get("motors") == "pi"

    # ------------------------------------------------------------------ pills
    def dispense(self, slot: int, quantity: int, timeout_s: float) -> int:
        """Release `quantity` pills from `slot` (1-5). Returns pills counted. Raises HardwareError on jam/empty."""
        if self.motors is None:
            raise HardwareError('The motors are switched off in config.json ("devices": {"motors": "off"})')
        with self._lock:
            return self.motors.dispense(slot, quantity, timeout_s)

    def test_slot(self, slot: int) -> None:
        if self.motors is None:
            raise HardwareError("The motors are switched off in config.json")
        with self._lock:
            self.motors.test_slot(slot)

    def alert(self, seconds: float) -> None:
        """Beep + vibrate for `seconds`. Returns straight away; never raises."""
        if self.alerter is None:
            return
        try:
            self.alerter.alert(seconds)
        except Exception as e:  # noqa: BLE001 - a broken buzzer must not stop a dose
            print(f"[hardware] could not beep: {e}")

    # ------------------------------------------------------------------ scale
    def read_weight(self) -> float | None:
        """Grams on the tray, or None when there is no (working, calibrated) scale."""
        if self.scale is None:
            return None
        try:
            grams = self.scale.read_grams()
            self.problems.pop("scale", None)
            return grams
        except HardwareError as e:
            if self.problems.get("scale") != str(e):
                print(f"[hardware] scale: {e}")
            self.problems["scale"] = str(e)
            return None

    def tare(self) -> None:
        if self.scale is None:
            raise HardwareError("There is no scale on this station")
        self.scale.tare()
        self.problems.pop("scale", None)

    # ------------------------------------------------------------------ status
    def describe(self) -> dict:
        """What is fitted and what is not working (sent to the server and shown on /api/state)."""
        problems = dict(self.problems)
        if self.cuff is not None:
            status = self.cuff.status()
            if status["state"] == "error":
                problems["blood_pressure"] = status["message"]
        return {"modes": dict(self.modes), "problems": problems}

    def close(self) -> None:
        for part in (self.motors, self.alerter, self.pulse, self.scale, self.temperature, self.cuff):
            if part is None:
                continue
            try:
                part.close()
            except Exception as e:  # noqa: BLE001
                print(f"[hardware] close: {e}")


def make_hardware(cfg: Config) -> Hardware:
    hw = Hardware()
    hw.modes = {part: cfg.mode(part) for part in PARTS}
    shared: dict = {}

    def bus():  # the I2C bus is only opened when a real I2C part asks for it
        if "bus" not in shared:
            from .pi_i2c import I2CBus

            shared["bus"] = I2CBus(int(cfg.i2c["bus"]))
        return shared["bus"]

    def attempt(part: str, build: Callable[[], object]):
        """Build one real part; on failure remember why instead of stopping the whole station."""
        try:
            return build()
        except HardwareError as e:
            hw.problems[part] = str(e)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "BadPinFactory":  # gpiozero found no way to reach the pins
                hw.problems[part] = "the GPIO pins are not available (not a Raspberry Pi, or python3-lgpio is missing)"
            else:
                hw.problems[part] = f"{type(e).__name__}: {e}"
        print(f"[hardware] {part}: NOT WORKING - {hw.problems[part]}")
        return None

    # --- scale (first: the pretend motors drop pretend pills onto the pretend scale)
    if hw.modes["scale"] == "simulator":
        hw.scale = SimScale()
    elif hw.modes["scale"] == "pi":

        def build_scale():
            from .pi_i2c import NAU7802, Scale

            scale = Scale(NAU7802(bus(), cfg.address("scale")), DATA_DIR / "scale.json")
            hw.scale = scale  # keep it even if begin() fails: it retries on the next reading
            scale.begin()
            return scale

        attempt("scale", build_scale)

    # --- motors (servos on the PCA9685 servo board), break beams, buzzers, vibration
    if hw.modes["motors"] == "simulator":
        hw.motors = SimMotors(hw.scale if isinstance(hw.scale, SimScale) else None)
        hw.alerter = SimAlerter()
    elif hw.modes["motors"] == "pi":

        def build_motors():
            from .pi_gpio import PiAlerter, PiMotors
            from .pi_i2c import PCA9685

            hw.alerter = PiAlerter(cfg.pins.get("buzzers") or [], cfg.pins.get("vibration"), cfg.buzzer_hz)
            return PiMotors(cfg.pins, cfg.motor, PCA9685(bus(), cfg.address("servos")))

        hw.motors = attempt("motors", build_motors) or BrokenMotors(hw.problems.get("motors", "unknown problem"))

    # --- finger sensor (heart rate + blood oxygen)
    if hw.modes["pulse_oximeter"] == "simulator":
        hw.pulse = SimPulseOximeter()
    elif hw.modes["pulse_oximeter"] == "pi":

        def build_pulse():
            from .pi_gpio import HubPins
            from .pi_i2c import PulseOximeter

            pins = HubPins(cfg.pins["pulse_reset"], cfg.pins["pulse_mfio"])
            pulse = PulseOximeter(bus(), cfg.address("pulse"), pins.reset_to_application_mode)
            hw.pulse = pulse  # kept even if it does not answer now: every vitals check starts it again
            pulse.begin()
            return pulse

        attempt("pulse_oximeter", build_pulse)

    # --- skin temperature
    if hw.modes["skin_temperature"] == "simulator":
        hw.temperature = SimTemperature()
    elif hw.modes["skin_temperature"] == "pi":

        def build_temperature():
            from .pi_i2c import Thermometer

            sensor = Thermometer(bus(), cfg.address("temperature"))
            hw.temperature = sensor  # kept even if nothing answers now: every reading looks for it again
            sensor.read_celsius()
            return sensor

        attempt("skin_temperature", build_temperature)

    # --- blood pressure cuff (starts listening when the station calls cuff.start())
    if hw.modes["blood_pressure"] == "simulator":
        hw.cuff = SimCuff()
    elif hw.modes["blood_pressure"] == "pi":
        from .cuff import BleCuff

        hw.cuff = BleCuff(DATA_DIR / "cuff.json")

    return hw
