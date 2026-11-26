"""
The three chips on the Raspberry Pi's I2C wires (GPIO2 = SDA, GPIO3 = SCL, bus 1):

  NAU7802   0x2A   24-bit amplifier for the load cell (the scale)
  MAX32664  0x55   "sensor hub" that runs the MAX30101 finger sensor and works out heart rate + SpO2
  MAX30205  0x48   skin temperature

Standard library only: Linux lets a program talk I2C by opening /dev/i2c-1.

NOT YET TRIED ON THE REAL CHIPS. The register sequences follow the manufacturers' datasheets and
SparkFun's open-source drivers for the same chips (Qwiic Scale NAU7802 and Bio Sensor Hub),
and tests/test_i2c.py checks them against pretend chips - but the first run on the Pi should go
through `python3 -m station.tools check` (see docs/HARDWARE.md).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from .hardware import HardwareError, PulseSample


# ============================================================================ the bus
class I2CBus:
    """Raw I2C through /dev/i2c-N. One lock, so chips never talk over each other."""

    I2C_SLAVE = 0x0703  # "the next read/write is for this address" (linux/i2c-dev.h)

    def __init__(self, number: int = 1):
        try:
            import fcntl
        except ImportError:  # Windows
            raise HardwareError("I2C only works on the Raspberry Pi") from None
        self._ioctl = fcntl.ioctl
        path = f"/dev/i2c-{number}"
        try:
            self._fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            raise HardwareError(
                f"{path} does not exist, so I2C is switched off. Run:  sudo raspi-config nonint do_i2c 0   then reboot "
                "(scripts/install.sh does this for you)"
            ) from None
        except PermissionError:
            raise HardwareError(f"No permission to use {path}. Run:  sudo usermod -aG i2c $USER   then log out and in again") from None
        self.lock = threading.RLock()

    def write(self, address: int, data) -> None:
        with self.lock:
            try:
                self._ioctl(self._fd, self.I2C_SLAVE, address)
                os.write(self._fd, bytes(data))
            except OSError as e:
                raise HardwareError(f"no answer from I2C address 0x{address:02X} ({e.strerror or e}) - check its wiring and power") from None

    def read(self, address: int, count: int) -> bytes:
        with self.lock:
            try:
                self._ioctl(self._fd, self.I2C_SLAVE, address)
                data = os.read(self._fd, count)
            except OSError as e:
                raise HardwareError(f"no answer from I2C address 0x{address:02X} ({e.strerror or e}) - check its wiring and power") from None
        if len(data) != count:
            raise HardwareError(f"I2C address 0x{address:02X} sent {len(data)} of {count} bytes")
        return data

    def read_register(self, address: int, register: int, count: int = 1) -> bytes:
        with self.lock:
            self.write(address, [register])
            return self.read(address, count)

    def write_register(self, address: int, register: int, value: int) -> None:
        self.write(address, [register, value & 0xFF])

    def present(self, address: int) -> bool:
        try:
            self.read(address, 1)
            return True
        except HardwareError:
            return False

    def close(self) -> None:
        os.close(self._fd)


# ============================================================================ NAU7802 (load cell amplifier)
class NAU7802:
    PU_CTRL, CTRL1, CTRL2, ADC_RESULT, ADC, PGA, PGA_PWR, REVISION = 0x00, 0x01, 0x02, 0x12, 0x15, 0x1B, 0x1C, 0x1F
    # bits of PU_CTRL
    RESET, POWER_DIGITAL, POWER_ANALOG, POWER_READY, CYCLE_START, CYCLE_READY, USE_LDO = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x80
    LDO_CODES = {4.5: 0, 4.2: 1, 3.9: 2, 3.6: 3, 3.3: 4, 3.0: 5, 2.7: 6, 2.4: 7}

    def __init__(self, bus, address: int = 0x2A, ldo_volts: float = 3.0):
        # 3.0 V, not 3.3: the chip's regulator needs to sit a little below its 3.3 V supply to be steady.
        self.bus, self.address, self.ldo = bus, address, self.LDO_CODES[ldo_volts]

    def _get(self, register: int) -> int:
        return self.bus.read_register(self.address, register)[0]

    def _set(self, register: int, value: int) -> None:
        self.bus.write_register(self.address, register, value)

    def _set_bits(self, register: int, mask: int) -> None:
        self._set(register, self._get(register) | mask)

    def _clear_bits(self, register: int, mask: int) -> None:
        self._set(register, self._get(register) & ~mask & 0xFF)

    def begin(self) -> None:
        """Reset the chip and set it up for a load cell: gain x128, 80 readings per second."""
        try:
            self._set_bits(self.PU_CTRL, self.RESET)
        except HardwareError as e:
            raise HardwareError(f"The scale's amplifier (NAU7802) was not found: {e}") from None
        time.sleep(0.001)
        self._clear_bits(self.PU_CTRL, self.RESET)
        self._set_bits(self.PU_CTRL, self.POWER_DIGITAL | self.POWER_ANALOG)
        deadline = time.monotonic() + 0.2
        while not self._get(self.PU_CTRL) & self.POWER_READY:
            if time.monotonic() > deadline:
                raise HardwareError("The scale's amplifier (NAU7802) did not power up")
            time.sleep(0.001)
        self._set_bits(self.PU_CTRL, self.CYCLE_START)

        self._set(self.CTRL1, (self._get(self.CTRL1) & 0b11000000) | (self.ldo << 3) | 0b111)  # regulator voltage, gain x128
        self._set_bits(self.PU_CTRL, self.USE_LDO)  # power the load cell from the chip's own regulator
        self._set(self.CTRL2, (self._get(self.CTRL2) & 0b10001111) | (0b011 << 4))  # 80 samples per second
        self._set_bits(self.ADC, 0x30)  # switch off the chopper clock (datasheet 9.1)
        self._set_bits(self.PGA_PWR, 0x80)  # enable the output capacitor (datasheet 9.14)
        self._clear_bits(self.PGA, 0x40)
        time.sleep(0.25)  # the regulator needs a moment
        self.average(10)  # throw away the first readings
        self.calibrate()

    def calibrate(self) -> None:
        """The chip's own internal offset calibration (not the grams calibration - that is `Scale.calibrate`)."""
        self._clear_bits(self.CTRL2, 0x03)
        self._set_bits(self.CTRL2, 0x04)  # CALS: start
        deadline = time.monotonic() + 1.0
        while self._get(self.CTRL2) & 0x04:
            if time.monotonic() > deadline:
                raise HardwareError("The scale's amplifier (NAU7802) did not finish its self-calibration")
            time.sleep(0.005)
        if self._get(self.CTRL2) & 0x08:
            raise HardwareError("The scale's amplifier (NAU7802) reported a self-calibration error - is the load cell connected?")

    def available(self) -> bool:
        return bool(self._get(self.PU_CTRL) & self.CYCLE_READY)

    def read_raw(self) -> int:
        b = self.bus.read_register(self.address, self.ADC_RESULT, 3)
        value = (b[0] << 16) | (b[1] << 8) | b[2]
        return value - (1 << 24) if value & 0x800000 else value  # 24-bit two's complement

    def average(self, samples: int = 16, timeout_s: float = 2.0) -> float:
        total, count, deadline = 0, 0, time.monotonic() + timeout_s
        while count < samples:
            if self.available():
                total += self.read_raw()
                count += 1
            elif time.monotonic() > deadline:
                raise HardwareError("The scale's amplifier (NAU7802) stopped giving readings")
            else:
                time.sleep(0.002)
        return total / count


class Scale:
    """
    Turns the amplifier's raw numbers into grams:  grams = (raw - offset) / counts_per_gram.
    `offset` (the empty tray) and `counts_per_gram` are found once with
        python3 -m station.tools scale tare
        python3 -m station.tools scale calibrate 100      (with a known 100 g weight on the tray)
    and saved in ~/.pillpal/scale.json. Until then read_grams() returns None.
    """

    def __init__(self, adc: NAU7802, file: Path):
        self.adc, self.file, self.ready = adc, file, False
        try:
            saved = json.loads(file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            saved = {}
        self.offset: float | None = saved.get("offset")
        self.counts_per_gram: float | None = saved.get("counts_per_gram")

    @property
    def calibrated(self) -> bool:
        return self.offset is not None and bool(self.counts_per_gram)

    def begin(self) -> None:
        self.adc.begin()
        self.ready = True

    def read_counts(self, samples: int = 16) -> float:
        try:
            if not self.ready:
                self.begin()
            return self.adc.average(samples)
        except HardwareError:
            self.ready = False  # set the chip up again next time (it may have lost power)
            raise

    def read_grams(self, samples: int = 16) -> float | None:
        counts = self.read_counts(samples)
        if not self.calibrated:
            return None
        return round((counts - self.offset) / self.counts_per_gram, 2)

    def tare(self, samples: int = 32) -> None:
        """Call with the tray empty: this weight becomes zero."""
        self.offset = self.read_counts(samples)
        self._save()

    def calibrate(self, known_grams: float, samples: int = 32) -> float:
        """Call after tare(), with a weight of exactly `known_grams` on the tray."""
        if self.offset is None:
            raise HardwareError("Zero the scale first (tare) with the tray empty")
        if known_grams <= 0:
            raise HardwareError("The known weight must be more than 0 grams")
        factor = (self.read_counts(samples) - self.offset) / known_grams
        if abs(factor) < 1:
            raise HardwareError("The reading hardly changed when the weight was added - check the load cell wiring")
        self.counts_per_gram = factor
        self._save()
        return factor

    def _save(self) -> None:
        self.file.write_text(json.dumps({"offset": self.offset, "counts_per_gram": self.counts_per_gram}))

    def close(self) -> None:
        pass


# ============================================================================ MAX32664 + MAX30101 (finger sensor)
def parse_pulse_samples(data: bytes) -> list[PulseSample]:
    """
    The hub's algorithm output, 6 bytes per sample:
        heart rate x10 (2 bytes) | confidence % | SpO2 x10 (2 bytes) | status (3 = finger detected)
    Anything that cannot be a real sample (padding, noise) is skipped.
    """
    samples = []
    for i in range(0, len(data) - 5, 6):
        b = data[i : i + 6]
        heart, confidence, oxygen, status = ((b[0] << 8) | b[1]) / 10, b[2], ((b[3] << 8) | b[4]) / 10, b[5]
        if confidence <= 100 and status <= 3 and heart <= 300 and oxygen <= 100:
            samples.append(PulseSample(heart, confidence, oxygen, status))
    return samples


class PulseOximeter:
    """
    Every command to the hub is: write [family, index, data...], wait, read [status, answer...].
    Status 0x00 means "done".
    """

    COMMAND_DELAY = 0.006
    ENABLE_DELAY = 0.06  # switching the sensor or an algorithm on/off takes longer
    STATUS = {0x01: "unknown command", 0x02: "not available", 0x03: "bad data format", 0x04: "bad value", 0x05: "busy, try again", 0xFF: "unknown error"}

    def __init__(self, bus, address: int = 0x55, reset: Callable[[], None] | None = None):
        self.bus, self.address, self._reset = bus, address, reset

    def _command(self, family: int, index: int, *data: int, delay: float | None = None, reply: int = 0) -> bytes:
        with self.bus.lock:
            self.bus.write(self.address, [family, index, *data])
            time.sleep(self.COMMAND_DELAY if delay is None else delay)
            answer = self.bus.read(self.address, 1 + reply)
        if answer[0] != 0x00:
            reason = self.STATUS.get(answer[0], "error")
            raise HardwareError(f"the finger sensor hub answered 0x{answer[0]:02X} ({reason}) to command {family:02X} {index:02X}")
        return answer[1:]

    def begin(self) -> None:
        """Restart the hub and make sure its normal program is running."""
        if self._reset:
            self._reset()
        try:
            mode = self._command(0x02, 0x00, reply=1)[0]
        except HardwareError as e:
            raise HardwareError(f"The finger sensor (MAX32664) was not found: {e}") from None
        if mode != 0x00:
            raise HardwareError(f"The finger sensor (MAX32664) started in mode 0x{mode:02X} instead of its normal program - check the MFIO and RESET wires")

    def version(self) -> str:
        v = self._command(0xFF, 0x03, reply=3)
        return f"{v[0]}.{v[1]}.{v[2]}"

    def start(self) -> None:
        """Switch the LEDs on and start the heart-rate / SpO2 algorithm. Readings appear a few seconds later."""
        self.begin()
        self._command(0x10, 0x00, 0x02)  # output: the algorithm's results only
        self._command(0x10, 0x01, 0x01)  # report as soon as one sample is ready
        self._command(0x52, 0x00, 0x01, delay=self.ENABLE_DELAY)  # automatic LED brightness
        self._command(0x44, 0x03, 0x01, delay=self.ENABLE_DELAY)  # MAX30101 on
        self._command(0x52, 0x02, 0x01, delay=self.ENABLE_DELAY)  # heart-rate + SpO2 algorithm, mode 1

    def read(self) -> PulseSample | None:
        """The newest sample, or None when the hub has nothing new."""
        self._command(0x00, 0x00, reply=1)  # hub status
        waiting = self._command(0x12, 0x00, reply=1)[0]
        if waiting == 0:
            return None
        samples = parse_pulse_samples(self._command(0x12, 0x01, reply=min(waiting, 20) * 6))
        return samples[-1] if samples else None

    def stop(self) -> None:
        """LEDs off. Never raises: it is called while cleaning up."""
        for family, index in ((0x52, 0x02), (0x44, 0x03), (0x52, 0x00)):
            try:
                self._command(family, index, 0x00, delay=self.ENABLE_DELAY)
            except HardwareError:
                pass

    def close(self) -> None:
        self.stop()


# ============================================================================ MAX30205 (skin temperature)
class MAX30205:
    def __init__(self, bus, address: int = 0x48):
        self.bus, self.address = bus, address

    def read_celsius(self) -> float:
        try:
            raw = self.bus.read_register(self.address, 0x00, 2)
        except HardwareError as e:
            raise HardwareError(f"The temperature sensor (MAX30205) was not found: {e}") from None
        return int.from_bytes(raw, "big", signed=True) * 0.00390625  # 1/256 of a degree per step

    def close(self) -> None:
        pass
