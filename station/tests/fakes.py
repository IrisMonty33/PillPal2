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

    def write_then_read(self, address, data, count):
        chip = self._chip(address)
        if hasattr(chip, "write_then_read"):  # a chip that minds whether the wires were let go of in between
            return chip.write_then_read(bytes(data), count)
        chip.write(bytes(data))
        return chip.read(count)

    def present(self, address):
        return address in self.chips


class FakeClock:
    """
    Pretend time, for testing a driver that waits: `mock.patch("station.pi_i2c.time", clock)` and
    nothing really sleeps - the clock just jumps forward.
    """

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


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


class FakeMLX90632:
    """
    The infrared thermometer, as its datasheet describes it:

      - 16-bit numbers at 16-bit addresses. It answers with the number at an address only when the
        read follows the address in the same exchange; a read on its own starts at the STATUS word.
      - While its mode is "continuous" it finishes a measurement every half second (of the pretend
        clock): number 1 and number 2 in turn, each filling three of the RAM words and setting the
        "new data" bit of STATUS.

    It starts with the calibration values and raw numbers of the worked example in the datasheet.
    """

    # Datasheet section 11.1.4, table 12: the calibration memory, word for word.
    EXAMPLE_CALIBRATION = {
        0x240C: 0x0103, 0x240D: 0x005D,  # P_R
        0x240E: 0xFAE5, 0x240F: 0x051C,  # P_G
        0x2410: 0x0000, 0x2411: 0x0000,  # P_T
        0x2412: 0x1900, 0x2413: 0x0000,  # P_O
        0x2424: 0xCFAE, 0x2425: 0x0051,  # Ea
        0x2426: 0x0103, 0x2427: 0x005D,  # Eb
        0x2428: 0x6351, 0x2429: 0x0350,  # Fa
        0x242A: 0x71F1, 0x242B: 0xFE25,  # Fb
        0x242C: 0xA7A4, 0x242D: 0xFDFF,  # Ga
        0x242E: 0x2600, 0x242F: 0x2A00,  # Gb, Ka
        0x2481: 0x4000, 0x2482: 0x0000,  # Ha, Hb
    }
    EXAMPLE_RAW = (-101, -99, 22500, -105, -103, 23000)  # table 13: RAM_4 ... RAM_9
    TWO_WORDS = ("P_R", "P_G", "P_T", "P_O", "Aa", "Ab", "Ba", "Bb", "Ca", "Cb", "Da", "Db", "Ea", "Eb", "Fa", "Fb", "Ga")  # from 0x240C on, in this order
    ONE_WORD = {"Gb": 0x242E, "Ka": 0x242F, "Ha": 0x2481, "Hb": 0x2482}
    CONTINUOUS = 0x0006  # both mode bits of the CONTROL word

    def __init__(self, clock=None, address=0x3A):
        self.address = address
        self.clock = clock or FakeClock()
        self.memory = {0x240B: 0x0105, **self.EXAMPLE_CALIBRATION}  # 0x240B: the version word of the "medical" chip
        self.raw = list(self.EXAMPLE_RAW)  # what its measurements produce from now on: RAM_4 ... RAM_9
        self.refresh_seconds = 0.5
        self.read_while_measuring = []  # addresses in the calibration memory that were read with a measurement running
        self.writes = []  # (address, value) of every word written
        self.exchanges = 0  # how many times it has been talked to
        self.power_up()

    def power_up(self):
        """As when power arrives: measuring continuously, nothing measured yet."""
        self.control, self.status, self.ram = self.CONTINUOUS, 0x0000, [0] * 9
        self._restart()

    def calibrate(self, **values):
        """Other calibration values, by the names the datasheet uses (whole numbers, as stored in the chip)."""
        for name, value in values.items():
            if name in self.ONE_WORD:
                self.memory[self.ONE_WORD[name]] = value & 0xFFFF
            else:
                where = 0x240C + 2 * self.TWO_WORDS.index(name)
                self.memory[where], self.memory[where + 1] = value & 0xFFFF, (value >> 16) & 0xFFFF  # lower half first

    def due(self):
        """When (on the pretend clock) the measurement it is making now will be finished."""
        self._run()
        return self._due

    # --- its own clockwork
    def _restart(self):
        self._next, self._due = 1, self.clock.now + self.refresh_seconds

    def _run(self):
        """Finish every measurement that the time that has passed allows."""
        while self.control & 0x0006 == self.CONTINUOUS and self.clock.now >= self._due:
            first = 3 * self._next  # measurement 1 fills RAM_4..RAM_6, measurement 2 fills RAM_7..RAM_9
            self.ram[first : first + 3] = self.raw[first - 3 : first]
            self.status = (self.status & ~0x007C) | (self._next << 2) | 0x0001  # which measurement + "new data"
            self._next, self._due = 3 - self._next, self._due + self.refresh_seconds

    # --- one word
    def _get(self, where):
        if 0x2400 <= where < 0x2500:
            if self.control & 0x0006 == self.CONTINUOUS:
                self.read_while_measuring.append(where)
            return self.memory.get(where, 0x0000)
        if where == 0x3001:
            return self.control
        if where == 0x3FFF:
            return self.status
        if 0x4000 <= where <= 0x4008:
            return self.ram[where - 0x4000] & 0xFFFF
        return 0xFFFF  # outside its memory

    def _set(self, where, value):
        self.writes.append((where, value))
        if 0x2400 <= where < 0x2500 or where == 0x3005:
            raise AssertionError(f"0x{value:04X} was written to 0x{where:04X}: the calibration memory survives only about 10 rewrites - nothing may write there")
        if where == 0x3001:
            measuring = self.control & 0x0006 == self.CONTINUOUS
            self.control = value
            if value & 0x0006 == self.CONTINUOUS and not measuring:
                self._restart()  # out of "halt": the measurements start again from number 1
        elif where == 0x3FFF:
            self.status = (self.status & ~0x0101) | (value & 0x0101)  # only "new data" and the brown-out flag can be written

    # --- on the wires
    def _tick(self):
        self.exchanges += 1
        self.clock.now += 0.001  # an exchange takes about a thousandth of a second
        self._run()

    def _words(self, where, count):
        out = bytearray()
        while len(out) < count:
            out += self._get(where).to_bytes(2, "big")
            where += 1
        return bytes(out[:count])

    def write(self, data):
        self._tick()
        where = (data[0] << 8) | data[1]
        for i in range(2, len(data) - 1, 2):
            self._set(where, (data[i] << 8) | data[i + 1])
            where += 1

    def read(self, count):
        self._tick()
        return self._words(0x3FFF, count)  # a read on its own always starts at STATUS

    def write_then_read(self, data, count):
        self._tick()
        return self._words((data[0] << 8) | data[1], count)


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
