"""
Motors, break beams, buzzer and the finger-sensor hub's pins, on gpiozero's pretend pins.
Skipped where gpiozero is not installed (a laptop); on the Pi it is always there.
"""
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

SERVO = dict(zip(range(1, 6), DEFAULT_PINS["servos"]))
BEAM = dict(zip(range(1, 6), DEFAULT_PINS["beams"]))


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

        motors = PiMotors(DEFAULT_PINS, {**DEFAULT_MOTOR, "min_gap_ms": 30, **overrides})
        self.closers.append(motors.close)
        return motors

    def drop_pills(self, slot, count, first_after=0.15, gap=0.12, active_low=True, seen=None):
        """Pretend pills fall through the beam of `slot`: the receiver's pin dips for 5 ms per pill."""
        pin = Device.pin_factory.pin(BEAM[slot])

        def run():
            time.sleep(first_after)
            for _ in range(count):
                if seen is not None:
                    seen.append(Device.pin_factory.pin(SERVO[slot]).state)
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
        servo = motors.servos[2]
        self.assertIsNone(servo.value)  # still at rest: no pulses at all
        duty = []
        self.drop_pills(2, 2, seen=duty)
        self.assertEqual(motors.dispense(2, 2, timeout_s=2), 2)
        self.assertIsNone(servo.value)
        self.assertTrue(all(d > 0 for d in duty), duty)  # the servo was being driven while the pills fell
        self.drop_pills(2, 1)
        self.assertEqual(motors.dispense(2, 1, timeout_s=2), 1)  # the counter starts fresh every time

    def test_other_slots_do_not_move(self):
        motors = self.motors()
        self.drop_pills(1, 1)
        motors.dispense(1, 1, timeout_s=2)
        self.assertTrue(all(motors.servos[s].value is None for s in range(1, 6)))

    def test_nothing_seen_means_jam_or_empty(self):
        motors = self.motors(jam_retries=1)
        started = time.monotonic()
        with self.assertRaises(HardwareError) as caught:
            motors.dispense(3, 1, timeout_s=0.2)
        self.assertIn("Slot 3: no pill detected", str(caught.exception))
        self.assertEqual(caught.exception.counted, 0)
        self.assertGreater(time.monotonic() - started, 0.2 + 0.4 + 0.2)  # first try, backwards wiggle, second try
        self.assertIsNone(motors.servos[3].value)  # and the motor is off afterwards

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
        self.assertGreater(motors.servos[1].value, 0)
        self.assertLess(motors.servos[2].value, 0)
        motors._stop(1)
        motors._stop(2)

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
        self.assertIsNone(motors.servos[1].value)

    def test_unknown_slot(self):
        with self.assertRaisesRegex(HardwareError, "no slot 9"):
            self.motors().dispense(9, 1, 1)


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
