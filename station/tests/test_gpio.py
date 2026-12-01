"""
Motors, break beams, buzzer and the finger-sensor hub's pins, on gpiozero's pretend pins - with
the servos on a pretend PCA9685 servo board.
Skipped where gpiozero is not installed (a laptop); on the Pi it is always there.
"""
import contextlib
import io
import threading
import time
import unittest
from unittest import mock

try:
    from gpiozero import Device
    from gpiozero.pins.mock import MockFactory, MockPWMPin
except ImportError:  # pragma: no cover
    Device = None

from station.config import DEFAULT_MOTOR, DEFAULT_PINS
from station.hardware import HardwareError

from .fakes import FakeBus, FakePCA9685

BEAM = dict(zip(range(1, 6), DEFAULT_PINS["beams"]))
OUTPUT = dict(zip(range(1, 6), DEFAULT_MOTOR["channels"]))  # slot -> the servo board output its servo is plugged into


@unittest.skipIf(Device is None, "gpiozero is not installed")
class GpioCase(unittest.TestCase):
    def setUp(self):
        Device.pin_factory = MockFactory(pin_class=MockPWMPin)
        self.closers = []

    def tearDown(self):
        for close in self.closers:
            close()
        Device.pin_factory.reset()

    def motors(self, **overrides):
        from station.pi_gpio import PiMotors
        from station.pi_i2c import PCA9685

        self.chip = FakePCA9685()
        self.bus = FakeBus(servos=self.chip)
        motors = PiMotors(DEFAULT_PINS, {**DEFAULT_MOTOR, "min_gap_ms": 30, **overrides}, PCA9685(self.bus))
        self.closers.append(motors.close)
        return motors

    def moves(self, slot):
        """What the servo of `slot` was told, in order: +1 forwards, -1 backwards, 0 stop."""
        return [0 if pulse is None else 1 if pulse > 1500 else -1 for output, pulse in self.chip.history if output == OUTPUT[slot]]

    def outputs(self):
        return [self.chip.pulse_us(output) for output in range(16)]

    def drop_pills(self, slot, count, first_after=0.15, gap=0.12, active_low=True, seen=None):
        """Pretend pills fall through the beam of `slot`: the receiver's pin dips for 5 ms per pill."""
        pin = Device.pin_factory.pin(BEAM[slot])

        def run():
            time.sleep(first_after)
            for _ in range(count):
                if seen is not None:
                    seen.append(self.chip.pulse_us(OUTPUT[slot]))
                pin.drive_low() if active_low else pin.drive_high()
                time.sleep(0.005)
                pin.drive_high() if active_low else pin.drive_low()
                time.sleep(gap)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread


class Motors(GpioCase):
    def test_turns_until_the_beam_has_counted_the_pills_then_stops(self):
        motors = self.motors()
        self.assertEqual(self.outputs(), [None] * 16)  # still at rest: no pulses at all
        pulses = []
        self.drop_pills(2, 2, seen=pulses)
        self.assertEqual(motors.dispense(2, 2, timeout_s=2), 2)
        self.assertIsNone(self.chip.pulse_us(OUTPUT[2]))
        self.assertTrue(all(p is not None and p > 1500 for p in pulses), pulses)  # the servo was being driven while the pills fell
        self.drop_pills(2, 1)
        self.assertEqual(motors.dispense(2, 1, timeout_s=2), 1)  # the counter starts fresh every time
        self.assertEqual(self.moves(2), [1, 0, 1, 0])  # forwards - stop, twice

    def test_other_slots_do_not_move(self):
        motors = self.motors()
        self.drop_pills(1, 1)
        motors.dispense(1, 1, timeout_s=2)
        self.assertEqual({output for output, _ in self.chip.history}, {OUTPUT[1]})
        self.assertEqual(self.outputs(), [None] * 16)

    def test_nothing_seen_means_jam_or_empty(self):
        motors = self.motors(jam_retries=1)
        started = time.monotonic()
        with self.assertRaises(HardwareError) as caught:
            motors.dispense(3, 1, timeout_s=0.2)
        self.assertIn("Slot 3: no pill detected", str(caught.exception))
        self.assertEqual(caught.exception.counted, 0)
        self.assertGreater(time.monotonic() - started, 0.2 + 0.4 + 0.2)  # first try, backwards wiggle, second try
        self.assertEqual(self.moves(3), [1, -1, 1, 0])  # and the motor is off afterwards

    def test_reports_how_many_fell_before_it_gave_up(self):
        motors = self.motors(jam_retries=0)
        self.drop_pills(4, 1)
        with self.assertRaises(HardwareError) as caught:
            motors.dispense(4, 3, timeout_s=0.4)
        self.assertEqual(caught.exception.counted, 1)

    def test_one_tumbling_pill_is_not_counted_twice(self):
        motors = self.motors(min_gap_ms=80, jam_retries=0)
        self.drop_pills(5, 2, gap=0.01)  # two beam breaks 15 ms apart = one pill
        with self.assertRaises(HardwareError) as caught:
            motors.dispense(5, 2, timeout_s=0.4)
        self.assertEqual(caught.exception.counted, 1)

    def test_an_extra_pill_is_still_counted(self):
        motors = self.motors()
        self.drop_pills(1, 2, gap=0.1)  # asked for one, two fall
        self.assertEqual(motors.dispense(1, 1, timeout_s=2), 2)

    def test_reverse_setting_turns_the_other_way(self):
        motors = self.motors(reverse=[False, True, False, False, False])
        motors._run(1, +1)
        motors._run(2, +1)
        self.assertGreater(self.chip.pulse_us(OUTPUT[1]), 1500)
        self.assertLess(self.chip.pulse_us(OUTPUT[2]), 1500)
        motors._stop(1)
        motors._stop(2)

    def test_speed_sets_how_far_the_pulse_is_from_standing_still(self):
        motors = self.motors(speed=0.5)
        motors._run(1, +1)
        self.assertAlmostEqual(self.chip.pulse_us(OUTPUT[1]), 1750, delta=3)  # 1500 = stand still, 2000 = full speed
        motors._run(1, -1)
        self.assertAlmostEqual(self.chip.pulse_us(OUTPUT[1]), 1250, delta=3)
        motors._stop(1)
        self.assertIsNone(self.chip.pulse_us(OUTPUT[1]))  # stopping means no pulses at all, not a "stand still" pulse

    def test_each_servo_is_on_the_output_named_in_the_settings(self):
        motors = self.motors(channels=[8, 9, 10, 11, 15])
        motors._run(5, +1)
        self.assertEqual([output for output, pulse in enumerate(self.outputs()) if pulse is not None], [15])
        motors._stop(5)

    def test_beams_that_work_the_other_way_round(self):
        motors = self.motors(beam_active_low=False)
        self.assertFalse(motors.beam_blocked(1))
        self.drop_pills(1, 1, active_low=False)
        self.assertEqual(motors.dispense(1, 1, timeout_s=2), 1)

    def test_gate_mechanism_opens_and_closes_once_per_pill(self):
        motors = self.motors(mechanism="gate", gate_open_seconds=0.05, gate_hold_seconds=0.3, gate_close_seconds=0.05)
        self.drop_pills(1, 2, first_after=0.1, gap=0.35)
        self.assertEqual(motors.dispense(1, 2, timeout_s=2), 2)
        with self.assertRaises(HardwareError):
            motors.dispense(1, 1, timeout_s=2)  # nothing falls this time
        self.assertEqual(self.outputs(), [None] * 16)

    def test_unknown_slot(self):
        with self.assertRaisesRegex(HardwareError, "no slot 9"):
            self.motors().dispense(9, 1, 1)

    def test_a_missing_servo_board_is_explained(self):
        from station.pi_gpio import PiMotors
        from station.pi_i2c import PCA9685

        with self.assertRaisesRegex(HardwareError, "PCA9685.*not found"):
            PiMotors(DEFAULT_PINS, DEFAULT_MOTOR, PCA9685(FakeBus()))
        self.motors()  # and the failed attempt did not keep hold of the break-beam pins

    def test_a_servo_board_that_stops_answering_still_reports_the_pills_that_fell(self):
        motors = self.motors()
        self.drop_pills(1, 1)
        threading.Timer(0.3, self.bus.chips.clear).start()  # the board comes unplugged after the first pill
        with self.assertRaisesRegex(HardwareError, "PCA9685.*stopped answering") as caught:
            motors.dispense(1, 2, timeout_s=0.3)
        self.assertEqual(caught.exception.counted, 1)
        self.bus.chips[self.chip.address] = self.chip  # plugged back in

    def test_closing_in_the_middle_of_a_dispense_leaves_every_servo_off(self):
        motors = self.motors(mechanism="gate", gate_open_seconds=0.05, gate_hold_seconds=0.05, gate_close_seconds=0.05, jam_retries=20)
        errors = []

        def dispense():
            try:
                motors.dispense(1, 1, timeout_s=2)
            except HardwareError as e:
                errors.append(str(e))

        thread = threading.Thread(target=dispense, daemon=True)
        thread.start()
        time.sleep(0.2)  # it is opening and closing the gate, waiting for a pill...
        motors.close()  # ...when the station is stopped. The servo board would go on pulsing by itself after the program has gone
        thread.join(2)
        self.assertEqual((thread.is_alive(), self.outputs()), (False, [None] * 16))
        self.assertIn("shutting down", errors[0])  # the dispense that was under way could not start the servo again
        with self.assertRaisesRegex(HardwareError, "shutting down"):
            motors._run(1, +1)
        self.assertEqual(self.outputs(), [None] * 16)


class FromTheSettings(GpioCase):
    """make_hardware() puts the motors together from config.json."""

    def hardware(self, bus):
        from station.config import Config
        from station.hardware import make_hardware

        cfg = Config(hardware="pi", devices={part: "off" for part in ("scale", "pulse_oximeter", "skin_temperature", "blood_pressure")})
        cfg.i2c["servos"], cfg.motor["channels"] = "0x41", [3, 4, 5, 6, 7]
        with mock.patch("station.pi_i2c.I2CBus", return_value=bus), contextlib.redirect_stdout(io.StringIO()):
            hw = make_hardware(cfg)
        self.closers.append(hw.close)
        return hw

    def test_the_servos_are_reached_through_the_servo_board(self):
        chip = FakePCA9685()
        chip.address = 0x41  # its address pads were soldered
        hw = self.hardware(FakeBus(servos=chip))
        self.assertEqual(hw.problems, {})
        hw.motors._run(1, +1)
        self.assertEqual([output for output in range(16) if chip.pulse_us(output) is not None], [3])
        hw.motors.close()
        self.assertEqual([chip.pulse_us(output) for output in range(16)], [None] * 16)

    def test_without_the_servo_board_the_motors_are_reported_as_not_working(self):
        hw = self.hardware(FakeBus())
        self.assertIn("PCA9685", hw.problems["motors"])
        with self.assertRaisesRegex(HardwareError, "The motors are not working.*PCA9685.*0x41"):
            hw.dispense(1, 1, 1)


class Alerts(GpioCase):
    def test_buzzer_gets_a_tone_and_stops(self):
        from station.pi_gpio import PiAlerter

        alerter = PiAlerter([18], 25, 4000)
        self.closers.append(alerter.close)
        buzzer, vibration = Device.pin_factory.pin(18), Device.pin_factory.pin(25)
        self.assertEqual(buzzer.frequency, 4000)
        alerter.alert(0.6)
        time.sleep(0.1)
        self.assertEqual((buzzer.state, vibration.state), (0.5, 1))  # half on / half off = a tone, not a click
        time.sleep(0.8)
        self.assertEqual((buzzer.state, vibration.state), (0, 0))

    def test_no_vibration_motor_and_two_buzzers(self):
        from station.pi_gpio import PiAlerter

        alerter = PiAlerter([18, 12], None, 2000)
        self.closers.append(alerter.close)
        alerter.alert(0.3)
        time.sleep(0.1)
        self.assertEqual((Device.pin_factory.pin(18).state, Device.pin_factory.pin(12).state), (0.5, 0.5))


class Hub(GpioCase):
    def test_reset_into_application_mode(self):
        from station.pi_gpio import HubPins

        pins = HubPins(20, 21)
        reset, mfio = Device.pin_factory.pin(20), Device.pin_factory.pin(21)
        states = []
        with mock.patch("station.pi_gpio.time.sleep", side_effect=lambda s: states.append((reset.state, mfio.state, mfio.function))):
            pins.reset_to_application_mode()
        self.assertEqual(states[0], (0, 1, "output"))  # RESET held low while MFIO is high...
        self.assertEqual(states[1], (1, 1, "output"))  # ...then released: the hub starts its normal program
        self.assertEqual((reset.state, mfio.function), (1, "input"))  # afterwards MFIO belongs to the hub
        with mock.patch("station.pi_gpio.time.sleep"):
            pins.reset_to_application_mode()  # can be done again for the next vitals check


if __name__ == "__main__":
    unittest.main()
