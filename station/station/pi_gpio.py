"""
The parts wired to the Raspberry Pi's GPIO pins, driven with gpiozero (already installed on
Raspberry Pi OS; on the Pi 5 it uses the "lgpio" backend):

  5 x IR break beam                      one per slot; "sees" each pill fall and counts it
  PS1240 piezo buzzer(s)                 needs a tone (a square wave), not just on/off
  vibration motor                        on/off, through a transistor
  MAX32664 RESET + MFIO                  the two extra wires of the finger-sensor hub

and the part that works together with the break beams but is NOT on a GPIO pin:

  5 x FS90R continuous-rotation servo   one per slot; turns to release pills. They plug into the
                                         PCA9685 servo board, which the Pi talks to over I2C (pi_i2c.py)

Pin numbers come from config.json ("pins"), in GPIO/BCM numbering; which output of the servo board
each servo is on comes from "motor" -> "channels". docs/HARDWARE.md has the wiring tables.

NOT YET TRIED ON THE REAL PARTS. tests/test_gpio.py runs this file against gpiozero's pretend
pins and a pretend servo board, which proves the logic (counting, timeouts, retries) but not the
mechanics. Use `python3 -m station.tools motor 1`, `beams` and `dispense 1` to try each part on the Pi.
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
    # What an FS90R listens to: a 1.5 ms pulse = stand still; full speed is 0.5 ms shorter (one way) or longer (the other).
    STILL_US, FULL_SPEED_US = 1500, 500

    def __init__(self, pins: dict, motor: dict, servo_board):
        gz = _gpiozero()
        self.motor = motor
        self.speed = max(0.1, min(1.0, float(motor.get("speed", 0.5))))
        self.board = servo_board  # the PCA9685 (pi_i2c.py)
        self.channels = dict(zip(range(1, 6), motor["channels"]))  # slot -> the board output its servo is plugged into
        self._closed = False
        self._lock = threading.RLock()  # so that close() and a servo being started never overlap
        self.board.begin()  # every output off: nothing turns until we ask (and anything an earlier run left turning stops)
        active_low = bool(motor.get("beam_active_low", True))
        min_gap = float(motor.get("min_gap_ms", 60)) / 1000
        self.beams, self.counters = {}, {}
        for slot in range(1, 6):
            # pull_up=True: the pin rests HIGH and the receiver pulls it LOW while the beam is blocked.
            beam = gz.DigitalInputDevice(pins["beams"][slot - 1], pull_up=active_low)
            counter = PillCounter(min_gap)
            beam.when_activated = counter.hit
            self.beams[slot], self.counters[slot] = beam, counter

        # Door solenoid: energised = door released. Off at start, and it stays off unless a pill was dispensed.
        solenoid_pin = pins.get("solenoid")
        self.solenoid = gz.DigitalOutputDevice(solenoid_pin, initial_value=False) if solenoid_pin is not None else None
        self._solenoid_timer: threading.Timer | None = None

    # ------------------------------------------------------------------ one motor
    def _run(self, slot: int, direction: int) -> None:
        """direction +1 = the way that releases pills, -1 = backwards."""
        if self.motor.get("reverse", [False] * 5)[slot - 1]:
            direction = -direction
        with self._lock:
            if self._closed:  # the servo board keeps pulsing by itself: never start a servo that nobody will be there to stop
                raise HardwareError("The motors are switched off (the station is shutting down)")
            self.board.set_pulse(self.channels[slot], self.STILL_US + self.FULL_SPEED_US * self.speed * direction)

    def _stop(self, slot: int) -> None:
        self.board.off(self.channels[slot])  # no pulses at all: a continuous servo then stops dead

    def release_door(self) -> None:
        """Energise the door solenoid for `solenoid_seconds`, then let go (a solenoid must not be held on for long: it heats up)."""
        if self.solenoid is None:
            return
        seconds = float(self.motor.get("solenoid_seconds", 1.5))
        with self._lock:
            if self._closed:
                return
            if self._solenoid_timer:
                self._solenoid_timer.cancel()  # a second release extends the first instead of stacking
            self.solenoid.on()
            self._solenoid_timer = threading.Timer(seconds, self.solenoid.off)
            self._solenoid_timer.daemon = True
            self._solenoid_timer.start()

    def _check(self, slot: int) -> None:
        if slot not in self.channels:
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
            try:
                if self.motor.get("mechanism") == "gate":
                    self._gate(slot, quantity)
                else:
                    self._spin(slot, quantity, timeout_s)
            finally:
                self._stop(slot)
                time.sleep(0.3)  # a pill that was already falling still gets counted
        except HardwareError as e:
            e.counted = counter.count  # whatever went wrong (jam, empty, the servo board), say how many pills did fall
            raise
        finally:
            counter.active = False

        if counter.count > 0:  # only open the door when a pill really fell
            self.release_door()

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
            self._run(slot, -1)
            time.sleep(closing)
            self._stop(slot)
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
        try:
            with self._lock:
                self._closed = True
                self.board.all_off()  # left alone, the servo board would go on pulsing after this program has gone
        finally:
            if self._solenoid_timer:
                self._solenoid_timer.cancel()
            if self.solenoid:
                self.solenoid.close()  # gpiozero releases the pin, so the solenoid drops out
            for beam in self.beams.values():
                beam.close()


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
