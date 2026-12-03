"""
The four chips on the Raspberry Pi's I2C wires (GPIO2 = SDA, GPIO3 = SCL, bus 1):

  NAU7802   0x2A   24-bit amplifier for the load cell (the scale)
  MAX32664  0x55   "sensor hub" that runs the MAX30101 finger sensor and works out heart rate + SpO2
  MLX90632  0x3A   skin temperature, infrared (0x3B on some boards) - or a MAX30205 (contact) at 0x48
  PCA9685   0x40   the servo board: makes the pulses for the five servos (it also answers on 0x70)

Standard library only: Linux lets a program talk I2C by opening /dev/i2c-1.

NOT YET TRIED ON THE REAL CHIPS. The register sequences follow the manufacturers' datasheets and
the open-source drivers for the same chips (SparkFun's and Adafruit's for the NAU7802, the Bio
Sensor Hub and the PCA9685; Melexis's own for the MLX90632), and tests/test_i2c.py checks them
against pretend chips - but the first run on the Pi should go through
`python3 -m station.tools check` (see docs/HARDWARE.md).
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Callable

from .hardware import HardwareError, PulseSample


# ============================================================================ the bus
class _Message(ctypes.Structure):  # "struct i2c_msg" (linux/i2c.h): one write or one read
    _fields_ = [("address", ctypes.c_uint16), ("flags", ctypes.c_uint16), ("length", ctypes.c_uint16), ("data", ctypes.c_void_p)]


class _Exchange(ctypes.Structure):  # "struct i2c_rdwr_ioctl_data" (linux/i2c-dev.h): several of them, back to back
    _fields_ = [("messages", ctypes.c_void_p), ("count", ctypes.c_uint32)]


class I2CBus:
    """Raw I2C through /dev/i2c-N. One lock, so chips never talk over each other."""

    I2C_SLAVE = 0x0703  # "the next read/write is for this address" (linux/i2c-dev.h)
    I2C_RDWR = 0x0707  # "do these messages back to back, and only let go of the wires after the last one"
    READ = 0x0001  # a message with this flag reads; without it, it writes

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

    def write_then_read(self, address: int, data, count: int) -> bytes:
        """
        Write `data`, then read `count` bytes, as ONE exchange: the wires are not let go of in
        between (a "repeated start"). read_register() does let go, which most chips do not mind -
        but the MLX90632 only answers a question that is asked this way.
        """
        out = (ctypes.c_uint8 * len(data))(*data)
        back = (ctypes.c_uint8 * count)()
        messages = (_Message * 2)(
            _Message(address, 0, len(out), ctypes.addressof(out)),
            _Message(address, self.READ, count, ctypes.addressof(back)),
        )
        with self.lock:
            try:
                self._ioctl(self._fd, self.I2C_RDWR, _Exchange(ctypes.addressof(messages), 2))
            except OSError as e:
                raise HardwareError(f"no answer from I2C address 0x{address:02X} ({e.strerror or e}) - check its wiring and power") from None
        return bytes(back)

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


# ============================================================================ MLX90632 (skin temperature, infrared)
class MLX90632:
    """
    An infrared thermometer: it measures the heat coming off whatever is in front of its window (a
    fingertip resting on it) and its own temperature, and the fingertip's temperature is worked
    out from the two.

    The chip measures by itself, round and round. One answer needs two measurements of half a
    second each, so the first is there about a second after begin() and a fresh one every half
    second after that. Its STATUS word has a "new data" bit: the chip sets it when a measurement
    is finished, and we clear it once we have the numbers.

    Those numbers are raw. Turning them into degrees takes the calibration values the factory
    stored in the chip (read in begin()) and the formulas of its datasheet, section 11.1 - the
    same sums as Melexis's own driver (github.com/melexis/mlx90632-library). tests/test_i2c.py
    checks them against the worked example in the datasheet and the examples in that driver.

    Everything inside the chip is a 16-bit number at a 16-bit "address", and it only answers a
    read that follows the address without letting go of the wires: bus.write_then_read().
    """

    NAME = "MLX90632"
    ADDRESSES = (0x3A, 0x3B)  # which of the two depends on the breakout board (it is the chip's ADDR pin)

    VERSION = 0x240B  # its low byte is 5 for the generation of chip these formulas belong to
    # calibration value: (where it is, how many 16-bit words long, the power of two the datasheet scales it by)
    CALIBRATION = {
        "P_R": (0x240C, 2, -8), "P_G": (0x240E, 2, -20), "P_T": (0x2410, 2, -44), "P_O": (0x2412, 2, -8),
        "Ea": (0x2424, 2, -16), "Eb": (0x2426, 2, -8), "Fa": (0x2428, 2, -46), "Fb": (0x242A, 2, -36), "Ga": (0x242C, 2, -36),
        "Gb": (0x242E, 1, -10), "Ka": (0x242F, 1, -10), "Ha": (0x2481, 1, -14), "Hb": (0x2482, 1, -10),
    }
    CONTROL, STATUS = 0x3001, 0x3FFF
    RAM_4 = 0x4003  # the raw numbers of the two measurements are RAM_4 ... RAM_9
    MODE, HALT, CONTINUOUS = 0x0006, 0x0000, 0x0006  # bits of CONTROL: stand still / keep measuring
    NEW_DATA = 0x0001  # bit of STATUS

    EMISSIVITY = 1.0  # how well the object radiates, 0-1. Skin is close to 1, and 1 is what Melexis's driver assumes
    STALE_SECONDS = 3  # nothing new for this long = not used for a while, or something changed: set the chip up again
    WAIT_SECONDS = 5  # the longest a first answer can take, even from a chip set to its slowest
    POLL_SECONDS = 0.02

    def __init__(self, bus, address: int = 0x3A):
        self.bus, self.address, self.ready = bus, address, False
        self.calibration: dict = {}
        self.own_celsius: float | None = None  # the chip's own temperature at the last reading (handy when checking the wiring)
        self._celsius: float | None = None
        self._at = 0.0  # when the last measurement was picked up (or, before the first one, when the chip was set up)
        self._seen: set = set()  # which of the two measurements have been made since begin()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ one 16-bit number in or out
    def _problem(self, e: HardwareError) -> HardwareError:
        return HardwareError(f"The temperature sensor (MLX90632) {'stopped answering' if self.ready else 'was not found'}: {e}")

    def _get(self, where: int) -> int:
        try:
            b = self.bus.write_then_read(self.address, [where >> 8, where & 0xFF], 2)
        except HardwareError as e:
            raise self._problem(e) from None
        return (b[0] << 8) | b[1]

    def _put(self, where: int, value: int) -> None:
        try:
            self.bus.write(self.address, [where >> 8, where & 0xFF, value >> 8, value & 0xFF])
        except HardwareError as e:
            raise self._problem(e) from None

    def _get_signed(self, where: int, words: int = 1) -> int:
        """A number that can be negative. One that is two words long keeps its lower half first."""
        value = self._get(where) if words == 1 else self._get(where) | (self._get(where + 1) << 16)
        bits = 16 * words
        return value - (1 << bits) if value >> (bits - 1) else value

    # ------------------------------------------------------------------ setting up
    def begin(self) -> None:
        """Check it is the right chip, read its calibration and start its measurements afresh."""
        with self._lock:
            self.ready = False
            version = self._get(self.VERSION)
            if version & 0xFF != 5:
                raise HardwareError(f"The chip at I2C address 0x{self.address:02X} is not an MLX90632 that PillPal can read (its version word is 0x{version:04X})")
            control = self._get(self.CONTROL) & ~self.MODE  # only the mode bits are ours to change
            self._put(self.CONTROL, control | self.HALT)  # the datasheet: no measuring while the calibration memory is read
            self.calibration = {name: self._get_signed(where, words) * 2.0**power for name, (where, words, power) in self.CALIBRATION.items()}
            self._put(self.CONTROL, control | self.CONTINUOUS)
            self._put(self.STATUS, self._get(self.STATUS) & ~self.NEW_DATA)  # whatever it measured before now does not count
            self._seen, self._celsius, self._at = set(), None, time.monotonic()
            self.ready = True

    # ------------------------------------------------------------------ reading
    def read_celsius(self) -> float:
        """The temperature of whatever is in front of the sensor, measured within the last few seconds."""
        with self._lock:
            if not self.ready or time.monotonic() - self._at > self.STALE_SECONDS:
                self.begin()  # first use, or not used for a while: a clean start, so nothing that happened meanwhile matters
            self._collect()
            deadline = time.monotonic() + self.WAIT_SECONDS
            while self._celsius is None:  # only after begin(): the wait for its two measurements, about a second
                if time.monotonic() > deadline:
                    self.ready = False
                    raise HardwareError("The temperature sensor (MLX90632) answers but is not measuring")
                time.sleep(self.POLL_SECONDS)
                self._collect()
            return self._celsius

    def _collect(self) -> None:
        """Pick up the measurement the chip has finished since we last looked - if there is one."""
        status = self._get(self.STATUS)
        if not status & self.NEW_DATA:
            return
        which = (status >> 2) & 0x1F  # the chip numbers the two measurements PillPal uses 1 and 2
        if which not in (1, 2):
            self.ready = False
            raise HardwareError(f"The temperature sensor (MLX90632) is making measurement number {which} instead of its normal two - switch its power off and on")
        self._seen.add(which)
        self._put(self.STATUS, status & ~self.NEW_DATA)
        raw = [self._get_signed(self.RAM_4 + i) for i in range(6)]
        if self._get(self.STATUS) & self.NEW_DATA:
            return  # another measurement finished while we were reading, so the six numbers may not belong together: next time
        if self._seen == {1, 2}:  # one answer needs both measurements
            self._celsius, self.own_celsius = self._convert(*raw)
            self._at = time.monotonic()

    def _convert(self, ram4: int, ram5: int, ram6: int, ram7: int, ram8: int, ram9: int) -> tuple:
        """
        Datasheet 11.1: the raw numbers -> (temperature of the object, temperature of the chip itself), in °C.
        RAM_6 and RAM_9 come from the chip's own temperature sensor. RAM_4, 5, 7 and 8 are the infrared
        signal, twice per measurement - averaged over both measurements, as Melexis's driver does.
        """
        k = self.calibration
        try:
            amb = (ram6 / 12) / (ram9 + k["Gb"] * ram6 / 12) * 2**19
            own = k["P_O"] + (amb - k["P_R"]) / k["P_G"] + k["P_T"] * (amb - k["P_R"]) ** 2
            signal = ((ram4 + ram5 + ram7 + ram8) / 4 / 12) / (ram9 + k["Ka"] * ram6 / 12) * 2**19
            ta = (amb - k["Eb"]) / k["Ea"] + 25  # the chip's own temperature again, the way the object formula wants it
            celsius = 25.0  # the formula needs its own answer to work, so: start from a guess and repeat - it settles at once
            for _ in range(5):
                sensitivity = self.EMISSIVITY * k["Fa"] * k["Ha"] * (1 + k["Ga"] * (celsius - 25) + k["Fb"] * (ta - 25))
                celsius = math.sqrt(math.sqrt(signal / sensitivity + (ta + 273.15) ** 4)) - 273.15 - k["Hb"]
        except (ArithmeticError, ValueError):  # a division by zero, or the root of a negative number
            own = math.nan
        if not -40 <= own <= 125:  # the chip itself cannot be colder or hotter than this and still work
            self.ready = False
            raise HardwareError("The temperature sensor (MLX90632) gave numbers that cannot be a temperature (it may have just been plugged in)")
        return celsius, own

    def close(self) -> None:
        pass


# ============================================================================ MAX30205 (skin temperature, by contact)
class MAX30205:
    """A contact thermometer: it reads its own temperature, which follows the fingertip resting on it."""

    NAME = "MAX30205"
    ADDRESSES = tuple(range(0x48, 0x50))  # which one depends on its address pads

    def __init__(self, bus, address: int = 0x48):
        self.bus, self.address = bus, address

    def begin(self) -> None:
        self.read_celsius()  # it needs no setting up: answering is enough

    def read_celsius(self) -> float:
        try:
            raw = self.bus.read_register(self.address, 0x00, 2)
        except HardwareError as e:
            raise HardwareError(f"The temperature sensor (MAX30205) was not found: {e}") from None
        return int.from_bytes(raw, "big", signed=True) * 0.00390625  # 1/256 of a degree per step

    def close(self) -> None:
        pass


# ============================================================================ the thermometer, whichever chip it is
class Thermometer:
    """
    The skin-temperature sensor - whichever of the two kinds PillPal knows is on the wires:

        MLX90632   infrared: reads the fingertip resting on its window     0x3A or 0x3B
        MAX30205   contact: takes the temperature of whatever touches it   0x48 (up to 0x4F)

    `address` comes from config.json ("i2c" -> "temperature") and is looked at first, then the
    other places a sensor can be - so a config.json written for one kind keeps working with the
    other, and nobody has to know which of its two addresses their MLX90632 board uses.
    """

    def __init__(self, bus, address: int = 0x3A):
        self.bus, self.address = bus, address
        self.chip = None  # the MLX90632 or MAX30205 that answered

    @staticmethod
    def places(address: int) -> list:
        """Every address a temperature sensor can be at, the one from config.json first."""
        return list(dict.fromkeys([address, *MLX90632.ADDRESSES, MAX30205.ADDRESSES[0]]))

    @property
    def name(self) -> str:
        return self.chip.NAME if self.chip else "not found"

    def begin(self) -> None:
        """Find the sensor. (Nothing there? read_celsius() looks again every time it is asked.)"""
        problem = None
        for address in self.places(self.address):
            chip = (MAX30205 if address in MAX30205.ADDRESSES else MLX90632)(self.bus, address)
            try:
                chip.begin()
            except HardwareError as e:
                if problem is None and self.bus.present(address):
                    problem = e  # something does answer there, but not as a sensor we can read: that is the story to tell
                continue
            self.chip = chip
            return
        *most, last = (f"0x{address:02X}" for address in self.places(self.address))
        raise problem or HardwareError(f"The temperature sensor was not found: nothing answers at I2C address {', '.join(most)} or {last} - check its wiring and power")

    def read_celsius(self) -> float:
        if self.chip is None:
            self.begin()
        return self.chip.read_celsius()

    def close(self) -> None:
        pass


# ============================================================================ PCA9685 (servo board)
class PCA9685:
    """
    16 outputs, each repeating one pulse 50 times a second. The length of that pulse is what a servo
    listens to: for a continuous-rotation servo 1.5 ms means "stand still", and a shorter or longer
    pulse means "turn" one way or the other - faster the further it is from 1.5 ms.

    The chip makes the pulses by itself, so their timing is exact however busy the Pi is. The other
    side of that: an output keeps pulsing until it is told to stop, even when this program is no
    longer running. So begin() starts by switching every output off, all_off() does the same on the
    way out, and every message to the chip is tried three times before giving up.
    """

    MODE1, MODE2, FIRST_OUTPUT, ALL_OUTPUTS_OFF, PRESCALE = 0x00, 0x01, 0x06, 0xFD, 0xFE  # registers
    ALLCALL, SLEEP, AUTO_INCREMENT, RESTART = 0x01, 0x10, 0x20, 0x80  # bits of MODE1
    TOTEM_POLE = 0x04  # MODE2: an output drives its wire both high and low (what a servo's signal wire expects)
    FULL_OFF = 0x10  # written to the last of an output's four registers: no pulses at all
    CLOCK_HZ = 25_000_000  # the chip's own clock. One pulse cycle is 4096 steps of (prescale + 1) clock ticks each

    def __init__(self, bus, address: int = 0x40, pulses_per_second: int = 50):
        self.bus, self.address, self.ready = bus, address, False
        self.prescale = round(self.CLOCK_HZ / 4096 / pulses_per_second) - 1  # 121
        self.step_us = (self.prescale + 1) * 1_000_000 / self.CLOCK_HZ  # 4.88 millionths of a second

    def _try(self, exchange: Callable[[], bytes | None]) -> bytes | None:
        """One I2C exchange, tried up to three times: a motor starting up can disturb the wires for an instant."""
        for _ in range(3):
            try:
                return exchange()
            except HardwareError as e:
                problem = e
                time.sleep(0.005)
        raise HardwareError(f"The servo board (PCA9685) {'stopped answering' if self.ready else 'was not found'}: {problem}")

    def _write(self, register: int, *values: int) -> None:
        self._try(lambda: self.bus.write(self.address, [register, *values]))

    def _output(self, channel: int) -> int:
        """Where the four registers of one output start: on (2 bytes), off (2 bytes)."""
        if channel not in range(16):
            raise HardwareError(f"The servo board (PCA9685) has outputs 0 to 15 - there is no output {channel}")
        return self.FIRST_OUTPUT + 4 * channel

    def begin(self) -> None:
        """Every output off, then wake the chip and set it to 50 pulses a second."""
        self.all_off()  # before anything else: a servo that an earlier run left turning stops here
        self._write(self.MODE2, self.TOTEM_POLE)
        self._write(self.MODE1, self.SLEEP | self.AUTO_INCREMENT | self.ALLCALL)  # the pulse rate can only be set while it sleeps
        self._write(self.PRESCALE, self.prescale)
        self._write(self.MODE1, self.AUTO_INCREMENT | self.ALLCALL)  # wake up
        time.sleep(0.005)  # its clock needs a moment to start
        self._write(self.MODE1, self.RESTART | self.AUTO_INCREMENT | self.ALLCALL)  # clears the chip's "I was asleep" flag
        self.ready = True

    def set_pulse(self, channel: int, microseconds: float) -> None:
        """Repeat a pulse of this length on one output, until off() or the next set_pulse()."""
        first = self._output(channel)
        steps = max(1, min(4095, round(microseconds / self.step_us)))
        with self.bus.lock:
            mode = self._try(lambda: self.bus.read_register(self.address, self.MODE1))[0]
            if mode & (self.SLEEP | self.AUTO_INCREMENT) != self.AUTO_INCREMENT:
                self.begin()  # the board lost power since begin(): it comes back asleep, with its settings gone
            # The pulse starts at step 0 and ends at step `steps`. All four registers travel in one message
            # (that is what AUTO_INCREMENT is for), so the chip goes from the old pulse to the new one in one go.
            self._write(first, 0, 0, steps & 0xFF, steps >> 8)

    def off(self, channel: int) -> None:
        """No pulses at all on one output: its wire stays low and a continuous-rotation servo stops dead."""
        self._write(self._output(channel) + 3, self.FULL_OFF)

    def all_off(self) -> None:
        self._write(self.ALL_OUTPUTS_OFF, self.FULL_OFF)
