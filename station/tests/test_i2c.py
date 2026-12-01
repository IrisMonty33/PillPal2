"""The I2C drivers (scale amplifier, finger-sensor hub, temperature sensor, servo board) against pretend chips."""
import tempfile
import unittest
from pathlib import Path

from station.hardware import HardwareError
from station.pi_i2c import MAX30205, NAU7802, PCA9685, I2CBus, PulseOximeter, Scale, parse_pulse_samples

from .fakes import FakeBus, FakeMAX30205, FakeMAX32664, FakeNAU7802, FakePCA9685


class Nau7802(unittest.TestCase):
    def setUp(self):
        self.chip = FakeNAU7802()
        self.adc = NAU7802(FakeBus(scale=self.chip))

    def test_begin_configures_the_chip_for_a_load_cell(self):
        self.adc.begin()
        r = self.chip.registers
        self.assertEqual(r[0x00] & 0x96, 0x96)  # digital + analog power, conversions running, internal regulator
        self.assertEqual(r[0x00] & 0x01, 0)  # no longer held in reset
        self.assertEqual(r[0x01], (0b101 << 3) | 0b111)  # 3.0 V regulator, gain x128
        self.assertEqual((r[0x02] >> 4) & 0b111, 0b011)  # 80 samples per second
        self.assertEqual(r[0x15] & 0x30, 0x30)
        self.assertEqual(r[0x1C] & 0x80, 0x80)

    def test_readings_are_signed_24_bit(self):
        self.adc.begin()
        for raw in (0, 1, -1, -1234, 8388607, -8388608, 123456):
            self.chip.raw = raw
            self.assertEqual(self.adc.read_raw(), raw)
        self.chip.raw = 5000
        self.assertEqual(self.adc.average(8), 5000)

    def test_missing_chip_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "NAU7802.*not found"):
            NAU7802(FakeBus()).begin()

    def test_self_calibration_error_is_reported(self):
        self.chip.calibration_error = True
        with self.assertRaisesRegex(HardwareError, "self-calibration error"):
            self.adc.begin()


class Scales(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.file = Path(self.dir.name) / "scale.json"
        self.chip = FakeNAU7802()
        self.bus = FakeBus(scale=self.chip)
        self.scale = Scale(NAU7802(self.bus), self.file)

    def tearDown(self):
        self.dir.cleanup()

    def test_tare_then_calibrate_then_weigh(self):
        self.chip.raw = 1000
        self.assertIsNone(self.scale.read_grams())  # not calibrated yet: no grams, but no error either
        self.scale.tare()
        self.chip.raw = 1000 + 100 * 420  # a 100 g weight; this load cell gives 420 counts per gram
        self.assertAlmostEqual(self.scale.calibrate(100), 420)
        self.chip.raw = 1000 + 294  # 0.7 g: two small pills
        self.assertEqual(self.scale.read_grams(), 0.7)
        self.chip.raw = 990  # drifted slightly below zero
        self.assertEqual(self.scale.read_grams(), -0.02)

        again = Scale(NAU7802(self.bus), self.file)  # the calibration survives a restart
        self.assertTrue(again.calibrated)
        self.chip.raw = 1000 + 4200
        self.assertEqual(again.read_grams(), 10.0)

    def test_calibration_needs_tare_first_and_a_real_change(self):
        with self.assertRaisesRegex(HardwareError, "Zero the scale first"):
            self.scale.calibrate(100)
        self.scale.tare()
        with self.assertRaisesRegex(HardwareError, "hardly changed"):
            self.scale.calibrate(100)

    def test_recovers_after_the_chip_disappears(self):
        self.chip.raw = 500
        self.scale.tare()
        del self.bus.chips[0x2A]
        with self.assertRaises(HardwareError):
            self.scale.read_counts()
        self.bus.chips[0x2A] = self.chip  # plugged back in (it lost its settings)
        self.chip.registers = [0] * 0x20
        self.assertEqual(self.scale.read_counts(), 500)
        self.assertEqual(self.chip.registers[0x01], (0b101 << 3) | 0b111)  # it was set up again


class FingerSensor(unittest.TestCase):
    def setUp(self):
        self.hub = FakeMAX32664()
        self.resets = []
        self.sensor = PulseOximeter(FakeBus(pulse=self.hub), reset=lambda: self.resets.append(1))
        self.sensor.COMMAND_DELAY = self.sensor.ENABLE_DELAY = 0

    def test_begin_resets_the_hub_and_checks_it_is_running(self):
        self.sensor.begin()
        self.assertEqual((self.resets, self.hub.commands), ([1], [(0x02, 0x00)]))
        self.assertEqual(self.sensor.version(), "10.1.0")

    def test_bootloader_mode_is_explained(self):
        self.hub.mode = 0x08
        with self.assertRaisesRegex(HardwareError, "MFIO and RESET"):
            self.sensor.begin()

    def test_missing_hub_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "MAX32664.*not found"):
            PulseOximeter(FakeBus()).begin()

    def test_start_sends_the_documented_setup(self):
        self.sensor.start()
        self.assertEqual(
            self.hub.commands[1:],
            [
                (0x10, 0x00, 0x02),  # output mode: algorithm data
                (0x10, 0x01, 0x01),  # FIFO threshold 1
                (0x52, 0x00, 0x01),  # automatic gain control on
                (0x44, 0x03, 0x01),  # MAX30101 on
                (0x52, 0x02, 0x01),  # heart-rate/SpO2 algorithm, mode 1
            ],
        )

    def test_read_returns_the_newest_sample(self):
        self.assertIsNone(self.sensor.read())  # nothing waiting
        self.hub.samples = [(0, 0, 0, 0), (715, 92, 975, 3), (724, 96, 981, 3)]
        sample = self.sensor.read()
        self.assertEqual((sample.heart_rate, sample.confidence, sample.spo2, sample.status, sample.finger), (72.4, 96, 98.1, 3, True))
        self.assertIsNone(self.sensor.read())  # the FIFO was emptied

    def test_garbage_after_the_samples_is_ignored(self):
        self.hub.samples = [(650, 88, 990, 3)]
        self.hub.padding = b"\xff" * 6
        self.assertEqual(self.sensor.read().heart_rate, 65.0)

    def test_an_error_status_raises(self):
        self.hub.status = 0x05
        with self.assertRaisesRegex(HardwareError, "0x05.*try again"):
            self.sensor.read()

    def test_stop_switches_everything_off_and_never_raises(self):
        self.sensor.stop()
        self.assertEqual(self.hub.commands, [(0x52, 0x02, 0x00), (0x44, 0x03, 0x00), (0x52, 0x00, 0x00)])
        PulseOximeter(FakeBus()).stop()  # unplugged: still no exception

    def test_parse_samples(self):
        data = bytes([0x02, 0xD0, 95, 0x03, 0xD4, 3]) + bytes([0xFF] * 6) + bytes([0x00, 0x00, 0, 0x00, 0x00, 0]) + b"\x01\x02"
        samples = parse_pulse_samples(data)
        self.assertEqual([(s.heart_rate, s.confidence, s.spo2, s.status) for s in samples], [(72.0, 95, 98.0, 3), (0.0, 0, 0.0, 0)])


class Temperature(unittest.TestCase):
    def test_conversion(self):
        chip = FakeMAX30205()
        sensor = MAX30205(FakeBus(temperature=chip))
        for celsius in (31.5, 37.0, 24.25, 0.0, -5.5):
            chip.celsius = celsius
            self.assertAlmostEqual(sensor.read_celsius(), celsius, places=2)

    def test_missing_sensor_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "MAX30205.*not found"):
            MAX30205(FakeBus()).read_celsius()


class ServoBoard(unittest.TestCase):
    def setUp(self):
        self.chip = FakePCA9685()
        self.bus = FakeBus(servos=self.chip)
        self.board = PCA9685(self.bus)

    def outputs(self):
        return [self.chip.pulse_us(output) for output in range(16)]

    def test_begin_wakes_the_chip_at_50_pulses_a_second_with_every_output_off(self):
        self.board.begin()
        r = self.chip.registers
        self.assertEqual(r[0xFE], 121)  # 25 MHz / 4096 steps / 50 pulses a second, minus 1
        self.assertEqual(r[0x00], 0x21)  # awake, with AUTO_INCREMENT on
        self.assertEqual(r[0x01], 0x04)  # outputs drive high and low
        self.assertEqual((self.outputs(), self.chip.history), ([None] * 16, []))  # nothing moved on the way there

    def test_pulse_lengths(self):
        self.board.begin()
        for microseconds in (1000, 1250, 1500, 1750, 2000):
            self.board.set_pulse(3, microseconds)
            self.assertAlmostEqual(self.chip.pulse_us(3), microseconds, delta=2.5)  # the chip counts in steps of 4.88
        self.assertEqual([output for output, pulse in enumerate(self.outputs()) if pulse is not None], [3])
        self.board.off(3)
        self.assertEqual(self.outputs(), [None] * 16)

    def test_begin_stops_a_servo_that_an_earlier_run_left_turning(self):
        self.board.begin()
        self.board.set_pulse(0, 1750)  # ...and then the program crashed: the chip carries on by itself
        self.board.set_pulse(4, 1250)
        self.chip.history.clear()
        PCA9685(self.bus).begin()  # the station starts again
        self.assertEqual(self.outputs(), [None] * 16)
        self.assertEqual(self.chip.history, [(0, None), (4, None)])  # straight to off, before anything else

    def test_begin_takes_over_a_chip_that_another_program_set_up_differently(self):
        self.chip.registers[0x00:0x02] = [0x00, 0x10]  # awake, no AUTO_INCREMENT, outputs upside down
        self.chip.registers[0xFE] = 0x03  # 1526 pulses a second
        self.board.begin()
        r = self.chip.registers
        self.assertEqual((r[0xFE], r[0x00], r[0x01]), (121, 0x21, 0x04))
        self.board.set_pulse(5, 1500)
        self.assertAlmostEqual(self.chip.pulse_us(5), 1500, delta=2.5)

    def test_all_off(self):
        self.board.begin()
        for output in (0, 7, 15):
            self.board.set_pulse(output, 1750)
        self.board.all_off()
        self.assertEqual(self.outputs(), [None] * 16)

    def test_sets_itself_up_again_after_losing_power(self):
        self.board.begin()
        self.chip.power_up()  # unplugged and plugged back in: asleep, its settings gone
        self.board.set_pulse(1, 1750)
        self.assertAlmostEqual(self.chip.pulse_us(1), 1750, delta=2.5)

    def test_a_disturbed_message_is_sent_again(self):
        self.board.begin()
        self.board.set_pulse(2, 1750)
        real, glitches = self.bus.write, [HardwareError("glitch")] * 2

        def flaky(address, data):
            if glitches:
                raise glitches.pop()
            real(address, data)

        self.bus.write = flaky
        self.board.off(2)  # the third attempt gets through
        self.assertIsNone(self.chip.pulse_us(2))
        glitches.extend([HardwareError("no answer")] * 3)
        with self.assertRaisesRegex(HardwareError, "PCA9685.*stopped answering: no answer"):
            self.board.off(2)

    def test_missing_chip_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "PCA9685.*not found"):
            PCA9685(FakeBus()).begin()

    def test_there_are_only_outputs_0_to_15(self):
        self.board.begin()
        for output in (16, -1):
            with self.assertRaisesRegex(HardwareError, "no output"):
                self.board.set_pulse(output, 1500)
            with self.assertRaisesRegex(HardwareError, "no output"):
                self.board.off(output)
        self.assertEqual(self.chip.history, [])


class RealBus(unittest.TestCase):
    def test_i2c_switched_off_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "raspi-config"):
            I2CBus(97)  # /dev/i2c-97 does not exist anywhere


if __name__ == "__main__":
    unittest.main()
