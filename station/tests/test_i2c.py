"""The I2C drivers (scale amplifier, finger-sensor hub, temperature sensors, servo board) against pretend chips."""
import contextlib
import ctypes
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from station import pi_i2c
from station.hardware import HardwareError
from station.pi_i2c import MAX30205, MLX90632, NAU7802, PCA9685, I2CBus, PulseOximeter, Scale, Thermometer, parse_pulse_samples

from .fakes import FakeBus, FakeClock, FakeMAX30205, FakeMAX32664, FakeMLX90632, FakeNAU7802, FakePCA9685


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


class PretendTime(unittest.TestCase):
    """For drivers that wait: the pretend chip keeps pretend time, so half a second passes in an instant."""

    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("station.pi_i2c.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def took(self, action):
        """(what `action` returned, how many pretend seconds it took)"""
        start = self.clock.now
        result = action()
        return result, self.clock.now - start


# Melexis's driver comes with examples: these calibration values and raw numbers must give these temperatures
# (github.com/melexis/mlx90632-library, test/TestDSP.c). Each "object" pair is one number per measurement.
MELEXIS_CALIBRATION = dict(P_R=0x00587F5B, P_G=0x04A10289, P_T=0xFFF966F8 - (1 << 32), P_O=0x00001E0F, Ea=4859535, Eb=5686508,
                           Fa=53855361, Fb=42874149, Ga=-14556410, Ha=16384, Hb=0, Gb=9728, Ka=10752)
MELEXIS_CHIP_RAW = (22454, 23030)  # the chip's own temperature sensor: RAM_6, RAM_9 -> 48.724 °C
MELEXIS_OBJECTS = {  # (first measurement, second measurement): °C
    (609, 611): 55.507, (149, 151): 51.123, (-149, -151): 48.171, (-147, -149): 48.192,
    (32767, 32767): 212.844, (-5000, -5000): -16.653, (26901, 26899): 193.917, (27105, 27095): 194.599,
}
MELEXIS_OBJECTS_HB_10240 = {(609, 611): 45.495, (149, 151): 41.121, (-149, -151): 38.174, (32767, 32767): 202.628, (-5000, -5000): -26.457}
MELEXIS_CHIP_ITSELF = {(22454, 23030): 48.724, (100, 150): -18.734, (32767, 32766): 53.350}  # (RAM_6, RAM_9): °C


class InfraredThermometer(PretendTime):
    def setUp(self):
        super().setUp()
        self.fresh()

    def fresh(self):
        """A chip that has just been given power, and a driver that has not talked to it yet."""
        self.chip = FakeMLX90632(self.clock)
        self.bus = FakeBus(temperature=self.chip)
        self.sensor = MLX90632(self.bus)

    def show(self, *raw):
        """The chip looks at something else (RAM_4 ... RAM_9); a second later both its measurements have seen it."""
        self.chip.raw = list(raw)
        self.clock.sleep(1.1)
        return self.sensor.read_celsius()

    # --- the sums
    def test_the_worked_example_in_the_datasheet(self):
        # Section 11.1.4 works with the first measurement's two numbers only (-101 and -99) and arrives at
        # "To = 27.20351053" and "Ta = 28.395". Here both measurements saw those same two numbers.
        self.assertAlmostEqual(self.show(-101, -99, 22500, -101, -99, 23000), 27.20351053, places=6)
        self.assertAlmostEqual(self.sensor.own_celsius, 28.395, delta=0.0005)

    def test_the_calibration_is_scaled_as_in_the_datasheet(self):
        self.sensor.begin()
        printed = dict(P_R=23809.01, P_G=81.81125, P_T=0, P_O=25, Ea=81.81125, Eb=23809.01, Fa=7.9e-07, Fb=-0.00045, Ga=-0.00049, Gb=9.5, Ka=10.5, Ha=1, Hb=0)  # table 12
        self.assertEqual(sorted(self.sensor.calibration), sorted(printed))
        for name, value in printed.items():
            with self.subTest(name):  # the table rounds them, so: within 1 %
                self.assertAlmostEqual(self.sensor.calibration[name], value, delta=abs(value) / 100)

    def test_the_examples_of_melexis_own_driver(self):
        self.chip.calibrate(**MELEXIS_CALIBRATION)
        for hb, examples in ((0, MELEXIS_OBJECTS), (10240, MELEXIS_OBJECTS_HB_10240)):
            self.chip.calibrate(Hb=hb)
            self.sensor.begin()
            for (first, second), celsius in examples.items():
                with self.subTest(Hb=hb, first=first, second=second):
                    self.assertAlmostEqual(self.show(first, first, MELEXIS_CHIP_RAW[0], second, second, MELEXIS_CHIP_RAW[1]), celsius, delta=0.002)
                    self.assertAlmostEqual(self.sensor.own_celsius, 48.724, delta=0.002)
        self.chip.calibrate(Hb=0)
        self.sensor.begin()
        for (ram6, ram9), celsius in MELEXIS_CHIP_ITSELF.items():
            with self.subTest(ram6=ram6, ram9=ram9):
                self.show(0, 0, ram6, 0, 0, ram9)
                self.assertAlmostEqual(self.sensor.own_celsius, celsius, delta=0.002)

    def test_both_measurements_count_equally(self):
        one = self.show(-101, -99, 22500, -101, -99, 23000)
        other = self.show(-105, -103, 22500, -105, -103, 23000)
        self.assertAlmostEqual(self.show(-101, -99, 22500, -105, -103, 23000), self.show(-103, -101, 22500, -103, -101, 23000), places=9)
        self.assertTrue(other < self.sensor.read_celsius() < one)

    # --- talking to the chip
    def test_begin_reads_the_calibration_with_the_chip_standing_still_then_starts_it_again(self):
        self.chip.control = 0x8206  # measuring, with two of the bits that are none of our business set
        self.sensor.begin()
        self.assertEqual(self.chip.read_while_measuring, [0x240B])  # only the "which chip are you" word
        self.assertEqual(self.chip.writes, [(0x3001, 0x8200), (0x3001, 0x8206), (0x3FFF, 0x0000)])  # stand still, measure, "nothing new yet"

    def test_the_first_reading_waits_for_both_measurements_and_later_ones_do_not_wait(self):
        self.sensor.begin()  # as when the station looks for the sensor at start-up
        celsius, seconds = self.took(self.sensor.read_celsius)
        self.assertTrue(0.9 < seconds < 1.2, seconds)  # two measurements of half a second each
        self.assertEqual(self.chip.status & 0x0001, 0)  # "new data" was taken
        self.assertEqual([where for where, _ in self.chip.writes].count(0x3001), 2)  # set up once (stopped, started), not again for the reading
        self.assertLess(self.chip.exchanges, 150)  # and while waiting it asks now and then, it does not hammer the wires
        for _ in range(5):
            self.clock.sleep(1)
            again, seconds = self.took(self.sensor.read_celsius)
            self.assertEqual(again, celsius)
            self.assertLess(seconds, 0.02)

    def test_a_reading_takes_in_the_chips_newest_measurement(self):
        self.sensor.read_celsius()
        self.chip.raw[0:2] = self.chip.raw[3:5] = 400, 402  # a fingertip arrives
        self.clock.sleep(0.6)
        halfway = self.sensor.read_celsius()  # one measurement has seen it, the other not yet
        self.clock.sleep(0.5)
        self.assertTrue(27 < halfway < self.sensor.read_celsius())

    def test_numbers_from_two_moments_are_never_mixed(self):
        # The chip finishes a measurement while its six numbers are being read, at every possible point in the reading.
        # Fine: the answer from before, or the answer with the new measurement in it. Not fine: half of each.
        fine = set()
        for milliseconds in [None, *range(13)]:
            self.fresh()
            before = self.sensor.read_celsius()
            self.clock.sleep(0.6)  # the chip has something new for us ...
            self.chip.raw[3:5] = 900, 1100  # ... and what it will see next is quite different
            if milliseconds is None:  # the plain case first: no clash, so these are the answers that are fine
                self.clock.sleep(0.5)
                fine = {before, self.sensor.read_celsius()}
                continue
            self.clock.now = self.chip.due() - milliseconds / 1000 - 0.0005
            self.assertIn(self.sensor.read_celsius(), fine, f"{milliseconds} ms before the measurement finished")
            self.assertIn(self.sensor.read_celsius(), fine)
        self.assertEqual(len(fine), 2)

    def test_numbers_that_cannot_be_worked_out_are_reported_not_crashed_on(self):
        for raw in ([0, 0, 0, 0, 0, 0], [-32768, -32768, 22500, -32768, -32768, 23000]):  # a division by zero; the root of a negative number
            self.fresh()
            self.sensor.read_celsius()
            with self.assertRaisesRegex(HardwareError, "cannot be a temperature"):
                self.show(*raw)

    def test_not_used_for_a_while_it_starts_afresh(self):
        self.sensor.read_celsius()
        self.clock.sleep(1.1)  # the chip measures on by itself, nobody asks ...
        self.chip.control = 0x0000  # ... then something stops it ...
        self.chip.raw[0:2] = self.chip.raw[3:5] = 400, 402  # ... and when it is next used, a fingertip is on it
        self.clock.sleep(60)
        celsius, seconds = self.took(self.sensor.read_celsius)
        self.assertEqual(self.chip.control, 0x0006)  # measuring again
        self.assertTrue(1.0 <= seconds < 1.2, seconds)  # and both measurements were made anew:
        self.assertEqual(celsius, self.show(400, 402, 22500, 400, 402, 23000))  # nothing from before is in the answer

    def test_another_sensor_plugged_in_meanwhile_is_read_with_its_own_calibration(self):
        self.show(609, 609, 22454, 611, 611, 23030)
        self.chip.calibrate(**MELEXIS_CALIBRATION)  # a different chip now sits on the wires
        self.chip.power_up()
        self.clock.sleep(30)
        self.assertAlmostEqual(self.sensor.read_celsius(), 55.507, delta=0.002)

    def test_just_plugged_back_in_it_is_not_believed_until_it_has_measured_properly(self):
        celsius = self.sensor.read_celsius()
        self.chip.power_up()  # lost power for a moment: back, but with only one of its two measurements made
        self.clock.sleep(0.6)
        with self.assertRaisesRegex(HardwareError, "cannot be a temperature"):
            self.sensor.read_celsius()
        self.assertEqual(self.sensor.read_celsius(), celsius)

    def test_a_disturbed_message_costs_one_reading_and_nothing_else(self):
        celsius = self.sensor.read_celsius()
        self.clock.sleep(1)
        with mock.patch.object(self.bus, "write_then_read", side_effect=HardwareError("glitch")):
            with self.assertRaisesRegex(HardwareError, "MLX90632.*stopped answering: glitch"):
                self.sensor.read_celsius()
        self.clock.sleep(1)
        again, seconds = self.took(self.sensor.read_celsius)
        self.assertEqual(again, celsius)
        self.assertLess(seconds, 0.02)  # no starting over

    def test_a_chip_that_never_measures_is_reported(self):
        self.chip.refresh_seconds = 10**9
        self.chip.power_up()
        started = self.clock.now
        with self.assertRaisesRegex(HardwareError, "MLX90632.*not measuring"):
            self.sensor.read_celsius()
        self.assertTrue(5 <= self.clock.now - started < 6)  # it gave the chip five seconds

    def test_a_chip_set_to_another_kind_of_measurement_is_reported(self):
        self.sensor.read_celsius()
        self.chip.refresh_seconds = 10**9
        self.chip.power_up()
        self.chip.status = (17 << 2) | 0x0001  # "new data", from measurement 17 (its extended range)
        with self.assertRaisesRegex(HardwareError, "measurement number 17"):
            self.sensor.read_celsius()

    def test_missing_chip_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "MLX90632.*not found.*0x3A"):
            MLX90632(FakeBus()).read_celsius()

    def test_another_chip_at_its_address_is_refused_and_left_alone(self):
        self.chip.memory[0x240B] = 0x0104
        with self.assertRaisesRegex(HardwareError, "0x3A is not an MLX90632.*0x0104"):
            self.sensor.read_celsius()
        self.assertEqual(self.chip.writes, [])


class WhicheverThermometer(PretendTime):
    """Thermometer finds the sensor that is actually fitted."""

    def infrared(self, address=0x3A):
        return FakeBus(temperature=FakeMLX90632(self.clock, address))

    def contact(self, address=0x48):
        chip = FakeMAX30205(31.5)
        chip.address = address
        return FakeBus(temperature=chip)

    def found(self, bus, configured):
        sensor = Thermometer(bus, configured)
        celsius = sensor.read_celsius()
        return sensor.name, sensor.chip.address, round(celsius, 2)

    def test_the_infrared_sensor_at_either_of_its_addresses(self):
        self.assertEqual(self.found(self.infrared(0x3A), 0x3A), ("MLX90632", 0x3A, 27.18))
        self.assertEqual(self.found(self.infrared(0x3B), 0x3A), ("MLX90632", 0x3B, 27.18))

    def test_a_config_written_for_one_sensor_works_with_the_other(self):
        self.assertEqual(self.found(self.infrared(0x3B), 0x48), ("MLX90632", 0x3B, 27.18))  # what a Pi set up before this sensor has
        self.assertEqual(self.found(self.contact(0x48), 0x3A), ("MAX30205", 0x48, 31.5))

    def test_a_contact_sensor_on_another_address_has_to_be_in_the_config(self):
        self.assertEqual(self.found(self.contact(0x4B), 0x4B), ("MAX30205", 0x4B, 31.5))
        with self.assertRaisesRegex(HardwareError, "not found"):
            self.found(self.contact(0x4B), 0x3A)

    def test_a_sensor_is_only_taken_on_once_it_has_given_a_reading(self):
        bus = self.contact(0x48)
        sensor = Thermometer(bus, 0x48)
        with mock.patch.object(bus, "read_register", side_effect=HardwareError("glitch")):
            with self.assertRaisesRegex(HardwareError, "MAX30205.*glitch"):
                sensor.read_celsius()
        self.assertIsNone(sensor.chip)
        self.assertEqual(sensor.read_celsius(), 31.5)

    def test_nothing_there_is_explained_and_looked_for_again_at_every_reading(self):
        bus = FakeBus()
        sensor = Thermometer(bus, 0x48)
        for _ in range(2):
            with self.assertRaisesRegex(HardwareError, "temperature sensor was not found.*0x48, 0x3A or 0x3B - check its wiring"):
                sensor.read_celsius()
        self.assertEqual(sensor.name, "not found")
        chip = FakeMLX90632(self.clock)
        bus.chips[chip.address] = chip  # plugged in at last
        self.assertAlmostEqual(sensor.read_celsius(), 27.18, places=2)
        self.assertEqual(sensor.name, "MLX90632")

    def test_something_else_at_the_infrared_sensors_address_is_explained(self):
        with self.assertRaisesRegex(HardwareError, "0x3A is not an MLX90632"):
            self.found(self.contact(0x3A), 0x3A)

    def test_from_the_settings(self):
        from station.config import Config
        from station.hardware import make_hardware

        cfg = Config(hardware="pi", devices={part: "off" for part in ("motors", "scale", "pulse_oximeter", "blood_pressure")})
        cfg.i2c["temperature"] = "0x48"  # a config.json from before the infrared sensor
        with mock.patch("station.pi_i2c.I2CBus", return_value=self.infrared(0x3A)):
            hw = make_hardware(cfg)
        self.assertEqual((hw.problems, hw.temperature.name), ({}, "MLX90632"))
        self.assertAlmostEqual(hw.temperature.read_celsius(), 27.18, places=2)

        cfg.i2c["temperature"] = "0x4B"  # a contact sensor with its address pads changed: only the config knows where it is
        with mock.patch("station.pi_i2c.I2CBus", return_value=self.contact(0x4B)):
            hw = make_hardware(cfg)
        self.assertEqual((hw.problems, hw.temperature.name), ({}, "MAX30205"))

        with mock.patch("station.pi_i2c.I2CBus", return_value=FakeBus()), contextlib.redirect_stdout(io.StringIO()) as said:
            hw = make_hardware(cfg)
        self.assertIn("temperature sensor was not found", hw.problems["skin_temperature"])
        self.assertIn("skin_temperature: NOT WORKING", said.getvalue())
        self.assertIsNotNone(hw.temperature)  # kept, so that it is found once it is plugged in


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

    def bus(self, linux):
        """An I2CBus whose requests go to `linux` (standing in for the kernel) instead of /dev/i2c-1."""
        bus = I2CBus.__new__(I2CBus)
        bus._fd, bus._ioctl, bus.lock = 7, linux, threading.RLock()
        return bus

    def test_write_then_read_is_one_request_holding_a_write_and_a_read(self):
        seen = {}

        def linux(fd, request, exchange):
            write, read = ctypes.cast(exchange.messages, ctypes.POINTER(pi_i2c._Message))[0:2]
            seen.update(fd=fd, request=request, messages=exchange.count, read=(read.address, read.flags, read.length),
                        write=(write.address, write.flags, ctypes.string_at(write.data, write.length)))
            ctypes.memmove(read.data, b"\x01\x05", 2)  # the chip's answer lands where the read message points

        self.assertEqual(self.bus(linux).write_then_read(0x3A, [0x24, 0x0B], 2), b"\x01\x05")
        self.assertEqual(seen, {"fd": 7, "request": 0x0707, "messages": 2, "write": (0x3A, 0, b"\x24\x0b"), "read": (0x3A, 1, 2)})

    def test_the_request_is_laid_out_the_way_linux_reads_it(self):
        # struct i2c_msg { __u16 addr; __u16 flags; __u16 len; __u8 *buf; }  and
        # struct i2c_rdwr_ioctl_data { struct i2c_msg *msgs; __u32 nmsgs; }  - on a 32-bit and on a 64-bit Raspberry Pi OS
        pointer = ctypes.sizeof(ctypes.c_void_p)
        message, exchange = pi_i2c._Message, pi_i2c._Exchange
        self.assertEqual((message.address.offset, message.flags.offset, message.length.offset, message.data.offset), (0, 2, 4, 8))
        self.assertEqual((ctypes.sizeof(message), exchange.messages.offset, exchange.count.offset, ctypes.sizeof(exchange)), (8 + pointer, 0, pointer, 2 * pointer))

    def test_no_answer_to_write_then_read_is_explained(self):
        def linux(fd, request, exchange):
            raise OSError(121, "Remote I/O error")

        with self.assertRaisesRegex(HardwareError, r"no answer from I2C address 0x3A \(Remote I/O error\)"):
            self.bus(linux).write_then_read(0x3A, [0x24, 0x0B], 2)


if __name__ == "__main__":
    unittest.main()
