"""config.json: defaults, the per-part overrides, and old or wrong settings."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from station.config import DEFAULT_MOTOR, DEFAULT_PINS, PARTS, load_config


class Config(unittest.TestCase):
    def load(self, settings=None, **env):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            if settings is not None:
                path.write_text(settings if isinstance(settings, str) else json.dumps(settings))
            clean = {k: v for k, v in os.environ.items() if not k.startswith("PILLPAL_")}
            with mock.patch.dict(os.environ, {**clean, "PILLPAL_CONFIG": str(path), "PILLPAL_DATA": folder, **env}, clear=True):
                return load_config()

    def test_defaults_are_a_simulator_with_auto_dispense(self):
        cfg = self.load()
        self.assertEqual((cfg.hardware, cfg.auto_dispense), ("simulator", True))
        self.assertEqual({part: cfg.mode(part) for part in PARTS}, {part: "simulator" for part in PARTS})
        self.assertEqual(cfg.pins, DEFAULT_PINS)
        self.assertEqual((cfg.motor["channels"], cfg.address("servos")), ([0, 1, 2, 3, 4], 0x40))  # the servo board

    def test_pi_with_single_parts_overridden(self):
        cfg = self.load({"hardware": "pi", "devices": {"blood_pressure": "simulator", "scale": "off"}})
        self.assertEqual([cfg.mode(p) for p in PARTS], ["pi", "off", "pi", "pi", "simulator"])

    def test_sections_keep_their_defaults_for_anything_not_mentioned(self):
        cfg = self.load({"pins": {"buzzers": 12, "vibration": None}, "motor": {"speed": 0.8, "reverse": True}, "i2c": {"temperature": "0x49"}})
        self.assertEqual((cfg.pins["beams"], cfg.pins["buzzers"], cfg.pins["vibration"]), ([17, 27, 22, 23, 24], [12], None))
        self.assertEqual((cfg.motor["speed"], cfg.motor["mechanism"], cfg.motor["reverse"]), (0.8, "spin", [True] * 5))
        self.assertEqual((cfg.motor["channels"], cfg.address("servos")), ([0, 1, 2, 3, 4], 0x40))
        self.assertEqual((cfg.address("temperature"), cfg.address("scale"), cfg.address("pulse")), (0x49, 0x2A, 0x55))

    def test_servo_board_settings(self):
        cfg = self.load({"motor": {"channels": [11, 12, 13, 14, 15]}, "i2c": {"servos": "0x41"}})
        self.assertEqual((cfg.motor["channels"], cfg.address("servos")), ([11, 12, 13, 14, 15], 0x41))

    def test_a_config_from_before_the_servo_board_still_loads(self):
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            cfg = self.load({"hardware": "pi", "pins": {"servos": [5, 6, 13, 19, 26], "beams": [17, 27, 22, 23, 24]}})
        self.assertEqual((cfg.pins, cfg.motor["channels"]), (DEFAULT_PINS, [0, 1, 2, 3, 4]))  # the old GPIO list is dropped
        self.assertIn('"pins" -> "servos" is no longer used', said.getvalue())

    def test_a_config_from_the_first_version_still_loads(self):
        old = {"api_url": "http://10.0.0.5:4000/api/v1/", "hardware": "gpio", "serial_port": "/dev/ttyACM0", "serial_baud": 115200,
               "auto_dispense": False, "firmware_version": "0.2.0"}
        cfg = self.load(old)
        self.assertEqual((cfg.hardware, cfg.auto_dispense, cfg.base_url), ("pi", False, "http://10.0.0.5:4000/api/v1"))

    def test_arduino_is_gone(self):
        with self.assertRaisesRegex(SystemExit, "no longer a hardware choice"):
            self.load({"hardware": "arduino"})

    def test_mistakes_are_explained(self):
        cases = [
            ('{"hardware": "pi",}', "not valid JSON"),
            ({"hardware": "raspberry"}, "not valid for"),
            ({"devices": {"cuff": "pi"}}, 'unknown part "cuff"'),
            ({"devices": {"scale": "on"}}, "not valid for scale"),
            ({"pins": {"beams": [17, 27, 22]}}, "exactly 5 pin numbers"),
            ({"motor": {"channels": [0, 1, 2]}}, "exactly 5 different outputs"),
            ({"motor": {"channels": [0, 1, 2, 3, 3]}}, "exactly 5 different outputs"),
            ({"motor": {"channels": [0, 1, 2, 3, 16]}}, "each 0 to 15"),
            ({"motor": {"channels": "0-4"}}, "exactly 5 different outputs"),
            ({"motor": {"mechanism": "iris"}}, '"spin" or "gate"'),
            ({"pins": [1, 2]}, "must be a {...} block"),
        ]
        for settings, message in cases:
            with self.subTest(settings=settings), self.assertRaises(SystemExit) as caught:
                self.load(settings)
            self.assertIn(message, str(caught.exception))

    def test_environment_variables_win(self):
        cfg = self.load({"hardware": "pi", "auto_dispense": True}, PILLPAL_HARDWARE="simulator", PILLPAL_AUTO_DISPENSE="false",
                        PILLPAL_LOCAL_PORT="9090", PILLPAL_DEVICES='{"scale": "off"}')
        self.assertEqual((cfg.hardware, cfg.auto_dispense, cfg.local_port, cfg.mode("scale")), ("simulator", False, 9090, "off"))

    def test_example_files_are_valid(self):
        folder = Path(__file__).resolve().parent.parent
        laptop = self.load((folder / "config.example.json").read_text())
        pi = self.load((folder / "config.pi.example.json").read_text())
        self.assertEqual((laptop.hardware, pi.hardware, laptop.auto_dispense, pi.auto_dispense), ("simulator", "pi", True, True))
        self.assertEqual(pi.pins, DEFAULT_PINS)  # the Pi example spells out the same wiring the code defaults to
        self.assertEqual((pi.motor, pi.i2c["servos"]), (DEFAULT_MOTOR, "0x40"))


if __name__ == "__main__":
    unittest.main()
