"""Pretend chips for the tests: they answer on a pretend I2C bus the way the real ones do (as far as the drivers care)."""
import threading

from station.hardware import HardwareError


class FakeBus:
    """Same methods as station.pi_i2c.I2CBus, but the 'wires' lead to the pretend chips below."""

    def __init__(self, **chips):
        self.lock = threading.RLock()
        self.chips = {chip.address: chip for chip in chips.values()}

    def _chip(self, address):
        if address not in self.chips:
            raise HardwareError(f"no answer from I2C address 0x{address:02X} (Remote I/O error) - check its wiring and power")
        return self.chips[address]

    def write(self, address, data):
        self._chip(address).write(bytes(data))

    def read(self, address, count):
        return self._chip(address).read(count)

    def read_register(self, address, register, count=1):
        with self.lock:
            self.write(address, [register])
            return self.read(address, count)

    def write_register(self, address, register, value):
        self.write(address, [register, value & 0xFF])

    def present(self, address):
        return address in self.chips


class FakeNAU7802:
    address = 0x2A

    def __init__(self):
        self.registers = [0] * 0x20
        self.pointer = 0
        self.raw = 0  # what the load cell "weighs", in ADC counts
        self.calibration_error = False

    def write(self, data):
        self.pointer = data[0]
        for value in data[1:]:
            if self.pointer == 0x00 and value & 0x01:  # RR: reset every register
                self.registers = [0] * 0x20
            self.registers[self.pointer] = value
            self.pointer += 1

    def read(self, count):
        out = bytearray()
        for _ in range(count):
            out.append(self._get(self.pointer))
            self.pointer += 1
        return bytes(out)

    def _get(self, register):
        value = self.registers[register]
        if register == 0x00:
            if value & 0x06 == 0x06:
                value |= 0x08  # powered up
            if value & 0x10:
                value |= 0x20  # a conversion is ready
        if register == 0x02:
            if value & 0x04:  # the self-calibration finishes the moment it is looked at
                self.registers[0x02] = value & ~0x04
                value = self.registers[0x02]
            if self.calibration_error:
                value |= 0x08
        if 0x12 <= register <= 0x14:
            return (self.raw & 0xFFFFFF).to_bytes(3, "big")[register - 0x12]
        return value


class FakeMAX32664:
    address = 0x55

    def __init__(self):
        self.mode = 0x00  # 0x00 = application, 0x08 = bootloader
        self.samples = []  # (heart x10, confidence, spo2 x10, status) waiting in the FIFO
        self.commands = []  # every command received, as tuples
        self.status = 0x00  # what to answer the next command with
        self.padding = b""  # extra bytes after the real samples
        self._last = None

    def write(self, data):
        self._last = tuple(data)
        self.commands.append(self._last)

    def read(self, count):
        family, index = self._last[0], self._last[1]
        payload = b""
        if (family, index) == (0x02, 0x00):
            payload = bytes([self.mode])
        elif (family, index) == (0xFF, 0x03):
            payload = bytes([10, 1, 0])
        elif (family, index) == (0x00, 0x00):
            payload = bytes([0x08])
        elif (family, index) == (0x12, 0x00):
            payload = bytes([len(self.samples)])
        elif (family, index) == (0x12, 0x01):
            for heart, confidence, oxygen, status in self.samples:
                payload += bytes([heart >> 8, heart & 0xFF, confidence, oxygen >> 8, oxygen & 0xFF, status])
            payload += self.padding
            self.samples = []
        answer = bytes([self.status]) + payload
        return answer[:count].ljust(count, b"\xff")


class FakePCA9685:
    """The servo board, starting the way the real chip does when it gets power: asleep, every output fully off."""

    address = 0x40

    def __init__(self):
        self.pointer = 0
        self.history = []  # (output, pulse) every time an output changes
        self.power_up()

    def power_up(self):
        self.registers = [0] * 256
        self.registers[0x00] = 0x11  # MODE1: asleep
        self.registers[0x01] = 0x04  # MODE2: outputs drive high and low
        self.registers[0xFE] = 0x1E  # prescaler: 200 pulses per second
        for output in range(16):
            self.registers[0x09 + 4 * output] = 0x10  # fully off

    def pulse_us(self, output):
        """The pulse this output keeps repeating, in microseconds. None = no pulses at all."""
        on_l, on_h, off_l, off_h = self.registers[0x06 + 4 * output : 0x0A + 4 * output]
        if self.registers[0x00] & 0x10 or off_h & 0x10:  # the chip is asleep, or this output is switched fully off
            return None
        steps = ((off_h << 8) | off_l) - ((on_h << 8) | on_l)
        return steps * (self.registers[0xFE] + 1) / 25  # one step = (prescaler + 1) ticks of the 25 MHz clock

    def write(self, data):
        before = [self.pulse_us(output) for output in range(16)]
        self.pointer = data[0]
        for value in data[1:]:
            if self.pointer == 0x00:
                if value & 0x80 and self.registers[0x00] & 0x10:
                    raise AssertionError("RESTART was written while the chip was still asleep - its datasheet wants it woken up first")
                value &= 0x7F  # writing the RESTART bit only clears it
            if 0xFA <= self.pointer <= 0xFD:  # the "all outputs" registers load that register of every output
                for output in range(16):
                    self.registers[0x06 + 4 * output + self.pointer - 0xFA] = value
            elif self.pointer != 0xFE or self.registers[0x00] & 0x10:  # the prescaler only listens while the chip sleeps
                self.registers[self.pointer] = value
            self._next()
        for output in range(16):
            if self.pulse_us(output) != before[output]:
                self.history.append((output, self.pulse_us(output)))

    def read(self, count):
        out = bytearray()
        for _ in range(count):
            out.append(self.registers[self.pointer])
            self._next()
        return bytes(out)

    def _next(self):
        if self.registers[0x00] & 0x20:  # the chip only moves on to the next register once AUTO_INCREMENT is switched on
            self.pointer = (self.pointer + 1) % 256


class FakeMAX30205:
    address = 0x48

    def __init__(self, celsius=31.5):
        self.celsius = celsius
        self.pointer = 0

    def write(self, data):
        self.pointer = data[0]

    def read(self, count):
        raw = int(round(self.celsius / 0.00390625)) & 0xFFFF
        return raw.to_bytes(2, "big")[:count]
