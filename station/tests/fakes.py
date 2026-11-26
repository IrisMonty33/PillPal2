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
