"""
The parts wired to the Raspberry Pi's GPIO pins, driven with gpiozero (already installed on
Raspberry Pi OS; on the Pi 5 it uses the "lgpio" backend):

  5 x FS90R continuous-rotation servo   one per slot; turns to release pills
  5 x IR break beam                      one per slot; "sees" each pill fall and counts it
  PS1240 piezo buzzer(s)                 needs a tone (a square wave), not just on/off
  vibration motor                        on/off, through a transistor
  MAX32664 RESET + MFIO                  the two extra wires of the finger-sensor hub

Pin numbers come from config.json ("pins"), in GPIO/BCM numbering - docs/HARDWARE.md has the wiring table.

NOT YET TRIED ON THE REAL PARTS. tests/test_gpio.py runs this file against gpiozero's pretend
pins, which proves the logic (counting, timeouts, retries) but not the mechanics. Use
`python3 -m station.tools motor 1`, `beams` and `dispense 1` to try each part on the Pi.
"""
from __future__ import annotations

import threading
import time
import warnings

from .hardware import HardwareError


def _gpiozero():
    try:
        import gpiozero
    except ImportError:
        raise HardwareError("gpiozero is missing. Run:  sudo apt install python3-gpiozero python3-lgpio") from None
    # gpiozero suggests the "pigpio" backend for steadier servo pulses, but pigpio does not work on a Pi 5.
    # For continuous-rotation servos a little jitter only changes the speed slightly, so the hint is noise.
    warnings.filterwarnings("ignore", category=gpiozero.PWMSoftwareFallback)
    warnings.filterwarnings("ignore", category=gpiozero.PinFactoryFallback)  # its "trying the next backend" chatter
    return gpiozero


class PillCounter:
    """Counts beam breaks. Two breaks closer together than `min_gap_s` are one pill (a tumbling pill can flicker the beam)."""

    def __init__(self, min_gap_s: float):
        self.min_gap = min_gap_s
        self.count = 0
        self.active = False
        self._last = 0.0
        self._lock = threading.Lock()
        self._event = threading.Event()

    def reset(self) -> None:
        with self._lock:
            self.count, self._last = 0, 0.0
        self._event.clear()

    def hit(self) -> None:
        """gpiozero calls this (from its own thread) each time the beam is blocked."""
        now = time.monotonic()
        with self._lock:
            if not self.active or now - self._last < self.min_gap:
                return
            self._last = now
            self.count += 1
        self._event.set()

    def wait(self, seconds: float) -> bool:
        """Wait up to `seconds` for another pill. True if one was counted."""
        seen = self._event.wait(seconds)
        self._event.clear()
        return seen


class PiMotors:
    MAX_RUN_SECONDS = 60  # no dispense may keep a motor running longer than this, whatever happens

    def __init__(self, pins: dict, motor: dict):
        gz = _gpiozero()
        self.motor = motor
        self.speed = max(0.1, min(1.0, float(motor.get("speed", 0.5))))
        active_low = bool(motor.get("beam_active_low", True))
        min_gap = float(motor.get("min_gap_ms", 60)) / 1000
        self.servos, self.beams, self.counters = {}, {}, {}
        for slot in range(1, 6):
            # initial_value=None: send no pulses, so the servo stays still until we ask it to move.
            self.servos[slot] = gz.Servo(pins["servos"][slot - 1], initial_value=None)
            # pull_up=True: the pin rests HIGH and the receiver pulls it LOW while the beam is blocked.
            beam = gz.DigitalInputDevice(pins["beams"][slot - 1], pull_up=active_low)
            counter = PillCounter(min_gap)
            beam.when_activated = counter.hit
            self.beams[slot], self.counters[slot] = beam, counter

    # ------------------------------------------------------------------ one motor
    def _run(self, slot: int, direction: int) -> None:
        """direction +1 = the way that releases pills, -1 = backwards."""
        if self.motor.get("reverse", [False] * 5)[slot - 1]:
            direction = -direction
        self.servos[slot].value = self.speed * direction

    def _stop(self, slot: int) -> None:
        self.servos[slot].value = None  # no pulses at all: a continuous servo then stops dead

    def _check(self, slot: int) -> None:
        if slot not in self.servos:
            raise HardwareError(f"There is no slot {slot}")

    def beam_blocked(self, slot: int) -> bool:
        return bool(self.beams[slot].is_active)

    # ------------------------------------------------------------------ dispensing
    def dispense(self, slot: int, quantity: int, timeout_s: float) -> int:
        self._check(slot)
        counter = self.counters[slot]
        counter.reset()
        counter.active = True
        try:
            if self.motor.get("mechanism") == "gate":
                self._gate(slot, quantity)
            else:
                self._spin(slot, quantity, timeout_s)
        finally:
            self._stop(slot)
            time.sleep(0.3)  # a pill that was already falling still gets counted
            counter.active = False
        return counter.count

    def _spin(self, slot: int, quantity: int, timeout_s: float) -> None:
        """Turn until the beam has counted `quantity` pills. Each pill gets `timeout_s`; a jam gets a backwards wiggle."""
        counter = self.counters[slot]
        retries = int(self.motor.get("jam_retries", 1))
        hard_stop = time.monotonic() + self.MAX_RUN_SECONDS
        self._run(slot, +1)
        deadline = time.monotonic() + timeout_s
        while counter.count < quantity:
            if counter.wait(0.05):
                deadline = time.monotonic() + timeout_s
                continue
            now = time.monotonic()
            if now < deadline and now < hard_stop:
                continue
            if retries <= 0 or now >= hard_stop:
                raise HardwareError(f"Slot {slot}: no pill detected (jam or empty)", counted=counter.count)
            retries -= 1
            print(f"[motors] slot {slot}: nothing seen for {timeout_s:.0f}s - backing up and trying again")
            self._run(slot, -1)
            time.sleep(0.4)
            self._run(slot, +1)
            deadline = time.monotonic() + timeout_s

    def _gate(self, slot: int, quantity: int) -> None:
        """Open, wait for a pill, close - once per pill (iris / trapdoor mechanisms)."""
        counter = self.counters[slot]
        opening = float(self.motor.get("gate_open_seconds", 0.35))
        holding = float(self.motor.get("gate_hold_seconds", 1.0))
        closing = float(self.motor.get("gate_close_seconds", 0.35))
        for _ in range(quantity + int(self.motor.get("jam_retries", 1))):
            if counter.count >= quantity:
                break
            self._run(slot, +1)
            time.sleep(opening)
            self._stop(slot)
            end = time.monotonic() + holding
            while counter.count < quantity and time.monotonic() < end:
                counter.wait(0.05)
            self._run(slot, -1)
            time.sleep(closing)
            self._stop(slot)
        if counter.count < quantity:
            raise HardwareError(f"Slot {slot}: no pill detected (jam or empty)", counted=counter.count)

    def test_slot(self, slot: int) -> None:
        """Move a slot briefly so someone can see that it works (pills may come out)."""
        self._check(slot)
        try:
            self._run(slot, +1)
            time.sleep(float(self.motor.get("gate_open_seconds", 0.35)) if self.motor.get("mechanism") == "gate" else 0.8)
            if self.motor.get("mechanism") == "gate":
                self._stop(slot)
                time.sleep(0.5)
                self._run(slot, -1)
                time.sleep(float(self.motor.get("gate_close_seconds", 0.35)))
        finally:
            self._stop(slot)

    def close(self) -> None:
        for slot in self.servos:
            self._stop(slot)
        for device in (*self.servos.values(), *self.beams.values()):
            device.close()


class PiAlerter:
    """Beeps the piezo buzzer(s) and pulses the vibration motor, in the background."""

    def __init__(self, buzzer_pins: list, vibration_pin: int | None, hz: int):
        gz = _gpiozero()
        # A PS1240 is a "passive" piezo: it only makes sound while its pin flips at an audible rate.
        # Half on / half off (value 0.5) at `hz` flips per second is that tone; value 0 is silence.
        self.buzzers = [gz.PWMOutputDevice(pin, frequency=hz, initial_value=0) for pin in buzzer_pins]
        self.vibration = gz.DigitalOutputDevice(vibration_pin) if vibration_pin is not None else None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def alert(self, seconds: float) -> None:
        with self._lock:
            self._stop.set()  # cut short a beep that is still playing
            self._stop = stop = threading.Event()
        threading.Thread(target=self._pattern, args=(seconds, stop), name="beep", daemon=True).start()

    def _sound(self, on: bool) -> None:
        for buzzer in self.buzzers:
            buzzer.value = 0.5 if on else 0
        if self.vibration is not None:
            self.vibration.value = 1 if on else 0

    def _pattern(self, seconds: float, stop: threading.Event) -> None:
        end = time.monotonic() + seconds
        try:
            while time.monotonic() < end and not stop.is_set():
                self._sound(True)
                if stop.wait(0.25):
                    break
                self._sound(False)
                if stop.wait(0.25):
                    break
        finally:
            if not stop.is_set() or self._stop is stop:
                self._sound(False)

    def close(self) -> None:
        self._stop.set()
        time.sleep(0.05)
        self._sound(False)
        for device in (*self.buzzers, *([self.vibration] if self.vibration is not None else [])):
            device.close()


class HubPins:
    """
    The RESET and MFIO wires of the MAX32664 finger-sensor hub. Holding MFIO high while RESET is
    pulsed low makes the hub start its normal program ("application mode") instead of its bootloader.
    Afterwards MFIO belongs to the hub (it uses it as an output), so the Pi lets go of it.
    """

    def __init__(self, reset_pin: int, mfio_pin: int):
        self._gz = _gpiozero()
        self._reset = self._gz.DigitalOutputDevice(reset_pin, initial_value=True)
        self._mfio_pin = mfio_pin
        self._mfio = None

    def reset_to_application_mode(self) -> None:
        if self._mfio is not None:
            self._mfio.close()
        mfio = self._gz.DigitalOutputDevice(self._mfio_pin, initial_value=True)
        self._reset.off()
        time.sleep(0.01)
        self._reset.on()
        time.sleep(1.0)  # the hub takes about a second to start
        mfio.close()
        self._mfio = self._gz.DigitalInputDevice(self._mfio_pin, pull_up=True)
