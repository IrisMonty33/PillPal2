"""The "Check vitals" flow with scripted sensors: what gets measured, saved, shown and flagged."""
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from station import vitals
from station.hardware import BloodPressureReading, Hardware, HardwareError, PulseSample
from station.vitals import VitalsManager, out_of_range

NOTHING = PulseSample(0, 0, 0, 0)
FINGER_NOT_READY = PulseSample(0, 0, 0, 3)
GOOD = PulseSample(72.4, 95, 98.2, 3)


class FakeApi:
    def __init__(self):
        self.reports, self.online = [], True

    def report(self, path, body):
        self.reports.append((path, body))
        return self.online

    def of(self, kind):
        return [body for path, body in self.reports if body["type"] == kind]


class ScriptedPulse:
    """Plays a list of samples, then repeats the last one for ever. An exception in the list is raised."""

    def __init__(self, script, fail_start=None):
        self.script, self.fail_start = script, fail_start
        self.position = self.started = self.stopped = 0

    def start(self):
        if self.fail_start:
            raise HardwareError(self.fail_start)
        self.started += 1
        self.position = 0

    def read(self):
        item = self.script[min(self.position, len(self.script) - 1)]
        self.position += 1
        if isinstance(item, Exception):
            raise item
        return item

    def stop(self):
        self.stopped += 1


class FakeThermometer:
    name = "MLX90632"

    def __init__(self, celsius=33.14):
        self.celsius = celsius

    def read_celsius(self):
        return self.celsius


class FakeCuff:
    def __init__(self, paired=True):
        self.state, self.paired, self.expected, self.pair_requests = "ready", paired, 0, 0

    def start(self, on_readings, on_event=None):
        self.on_readings = on_readings

    def expect_reading(self):
        self.expected += 1

    def request_pairing(self, seconds=90):
        self.pair_requests += 1
        self.state = "pairing"

    def cancel_pairing(self):
        self.state = "ready"

    def status(self):
        state = self.state if self.paired or self.state == "pairing" else "not_paired"
        return {"state": state, "message": "", "paired": self.paired, "address": "AA" if self.paired else None}


def wait_for(condition, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.005)
    return False


class VitalsCase(unittest.TestCase):
    def setUp(self):
        # Run the flow fast: 500 samples a second and short time limits.
        fast = dict(SAMPLES_PER_SECOND=500, SAMPLES_NEEDED=10, FINGER_WAIT_SECONDS=0.25, FINGER_TOTAL_SECONDS=0.6,
                    TEMPERATURE_ONLY_SECONDS=0.15, CUFF_WAIT_SECONDS=0.4, CUFF_STEP_LIMIT_SECONDS=2)
        for patcher in (mock.patch.multiple(vitals, **fast), mock.patch("builtins.print")):  # fast, and quiet
            patcher.start()
            self.addCleanup(patcher.stop)
        self.api, self.hw, self.toasts, self.claimed = FakeApi(), Hardware(), [], True

    def manager(self, pulse=None, thermometer=None, cuff=None):
        self.hw.pulse, self.hw.temperature, self.hw.cuff = pulse, thermometer, cuff
        manager = VitalsManager(self.api, self.hw, self.toasts.append, lambda: self.claimed)
        manager.start()
        self.addCleanup(lambda: manager.command("cancel"))
        return manager

    def session(self, manager):
        return manager.snapshot()["session"]

    def step(self, manager, step, state=None):
        def there():
            s = self.session(manager)
            return bool(s) and s["step"] == step and (state is None or s["finger" if step == "finger" else "cuff"]["state"] == state)

        self.assertTrue(wait_for(there), self.session(manager))


class FullCheck(VitalsCase):
    def test_finger_then_cuff_then_results(self):
        pulse = ScriptedPulse([NOTHING, NOTHING, FINGER_NOT_READY, PulseSample(70, 40, 97, 3), GOOD])
        cuff = FakeCuff()
        m = self.manager(pulse, FakeThermometer(), cuff)
        self.assertEqual(m.snapshot()["parts"], {"finger": True, "temperature": True, "cuff": True})
        m.begin()
        m.begin()  # a second tap does nothing
        self.step(m, "cuff", "waiting")
        self.assertTrue(wait_for(lambda: cuff.expected == 1))
        self.assertEqual((pulse.started, pulse.stopped), (1, 1))  # the LEDs are switched off again

        taken = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=20)
        cuff.on_readings([BloodPressureReading(118, 76, 70, mean=90, taken_at=taken, flags={"irregularPulse": True})])
        self.step(m, "results")

        s = self.session(m)
        self.assertEqual([c["kind"] for c in s["results"]], ["bloodPressure", "heartRate", "spo2", "temperature"])
        self.assertEqual([c.get("value") for c in s["results"]], [None, 72, 98, 33.1])
        self.assertEqual((s["anyFlagged"], s["queued"], s["notes"]), (False, False, []))

        heart, oxygen, temperature, pressure = (self.api.of(k)[0] for k in ("HEART_RATE", "SPO2", "TEMPERATURE", "BLOOD_PRESSURE"))
        self.assertEqual((heart["value"], heart["unit"], heart["meta"]["confidence"]), (72, "bpm", 95))
        self.assertEqual((oxygen["value"], oxygen["unit"]), (98, "%"))
        self.assertEqual((temperature["value"], temperature["unit"], temperature["meta"]), (33.1, "C", {"site": "skin", "sensor": "MLX90632"}))
        self.assertEqual(len({heart["recordedAt"], oxygen["recordedAt"], temperature["recordedAt"]}), 1)  # one moment = one card in the app
        self.assertEqual((pressure["systolic"], pressure["diastolic"], pressure["pulse"]), (118, 76, 70))
        self.assertEqual(pressure["recordedAt"], taken.strftime("%Y-%m-%dT%H:%M:%S.000Z"))  # the cuff's own time
        self.assertEqual(pressure["meta"], {"cuff": "A&D UA-651BLE", "irregularPulse": True, "mean": 90})
        self.assertTrue(all(path == "/device/vitals" for path, _ in self.api.reports))

        latest = m.snapshot()["latest"]
        self.assertEqual((latest["bloodPressure"]["systolic"], latest["spo2"]["value"], latest["temperature"]["site"]), (118, 98, "skin"))
        self.assertEqual(latest["pulse"]["value"], 72)  # the finger reading is newer than the cuff's
        m.command("done")
        self.assertIsNone(self.session(m))
        self.assertEqual(self.toasts, [])

    def test_out_of_range_readings_are_marked(self):
        m = self.manager(ScriptedPulse([PulseSample(128, 96, 87, 3)]), FakeThermometer(38.4))
        m.begin()
        self.step(m, "results")
        s = self.session(m)
        self.assertEqual([(c["kind"], c["flagged"], c["reason"]) for c in s["results"]],
                         [("heartRate", True, "high"), ("spo2", True, "low"), ("temperature", True, "high")])
        self.assertTrue(s["anyFlagged"])
        self.assertTrue(m.snapshot()["latest"]["spo2"]["flagged"])

    def test_readings_wait_in_the_queue_without_a_connection(self):
        self.api.online = False
        m = self.manager(ScriptedPulse([GOOD]))
        m.begin()
        self.step(m, "results")
        self.assertTrue(self.session(m)["queued"])

    def test_results_close_by_themselves(self):
        with mock.patch.object(vitals, "RESULTS_SHOW_SECONDS", 0.1):
            m = self.manager(ScriptedPulse([GOOD]))
            m.begin()
            self.step(m, "results")
            self.assertTrue(wait_for(lambda: self.session(m) is None))


class FingerStep(VitalsCase):
    def test_no_finger_then_try_again(self):
        pulse = ScriptedPulse([NOTHING])
        m = self.manager(pulse)
        m.begin()
        self.step(m, "finger", "failed")
        self.assertIn("No finger detected", self.session(m)["finger"]["message"])
        self.assertEqual(self.api.reports, [])
        pulse.script = [GOOD]
        m.command("retry")
        self.step(m, "results")
        self.assertEqual((pulse.started, pulse.stopped), (2, 2))

    def test_never_steady_then_skip(self):
        m = self.manager(ScriptedPulse([PulseSample(80, 30, 96, 3)]), cuff=FakeCuff())
        m.begin()
        self.step(m, "finger", "failed")
        self.assertIn("steady", self.session(m)["finger"]["message"])
        m.command("skip")
        self.step(m, "cuff", "waiting")

    def test_lifting_the_finger_starts_over(self):
        pulse = ScriptedPulse([GOOD] * 5 + [NOTHING] * 3 + [GOOD])
        m = self.manager(pulse)
        m.begin()
        self.step(m, "results")
        self.assertGreaterEqual(pulse.position, 5 + 3 + 10)  # the first five did not count

    def test_implausible_samples_do_not_count(self):
        pulse = ScriptedPulse([PulseSample(250, 99, 98, 3), PulseSample(72, 99, 55, 3), PulseSample(72, 79, 98, 3)] * 4 + [GOOD])
        m = self.manager(pulse)
        m.begin()
        self.step(m, "results")
        self.assertEqual(self.api.of("HEART_RATE")[0]["value"], 72)

    def test_sensor_that_does_not_answer(self):
        m = self.manager(ScriptedPulse([], fail_start="The finger sensor (MAX32664) was not found"))
        m.begin()
        self.step(m, "finger", "failed")
        self.assertIn("not answering", self.session(m)["finger"]["message"])
        self.assertIn("pulse_oximeter", self.hw.problems)

    def test_sensor_that_stops_answering_mid_way(self):
        m = self.manager(ScriptedPulse([GOOD, GOOD, HardwareError("no answer from I2C address 0x55")]))
        m.begin()
        self.step(m, "finger", "failed")
        self.assertIn("stopped answering", self.session(m)["finger"]["message"])

    def test_a_few_hiccups_are_forgiven(self):
        m = self.manager(ScriptedPulse([HardwareError("busy"), GOOD, HardwareError("busy"), None, GOOD]))
        m.begin()
        self.step(m, "results")

    def test_room_temperature_is_not_recorded_as_skin(self):
        m = self.manager(ScriptedPulse([GOOD]), FakeThermometer(22.5))
        m.begin()
        self.step(m, "results")
        self.assertEqual(self.api.of("TEMPERATURE"), [])
        self.assertIn("Skin temperature was not recorded", self.session(m)["notes"][0])

    def test_temperature_sensor_alone(self):
        m = self.manager(thermometer=FakeThermometer(31.26))
        self.assertEqual(m.snapshot()["parts"], {"finger": False, "temperature": True, "cuff": False})
        m.begin()
        self.step(m, "results")
        self.assertEqual([(b["type"], b["value"]) for _, b in self.api.reports], [("TEMPERATURE", 31.3)])

    def test_cancel_stops_the_sensor(self):
        pulse = ScriptedPulse([FINGER_NOT_READY])
        m = self.manager(pulse)
        m.begin()
        self.step(m, "finger", "measuring")
        m.command("cancel")
        self.assertIsNone(self.session(m))
        self.assertTrue(wait_for(lambda: pulse.stopped == 1))

    def test_no_sensors_at_all(self):
        m = self.manager()
        self.assertFalse(m.snapshot()["enabled"])
        m.begin()
        self.assertIsNone(self.session(m))
        self.assertIn("no vitals sensors", self.toasts[0])


class CuffStep(VitalsCase):
    def reading(self, systolic=121, minutes_ago=0.0, pulse=68):
        return BloodPressureReading(systolic, 79, pulse, taken_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))

    def test_no_reading_in_time(self):
        m = self.manager(ScriptedPulse([GOOD]), cuff=FakeCuff())
        m.begin()
        self.step(m, "results")
        s = self.session(m)
        self.assertEqual([c["kind"] for c in s["results"]], ["heartRate", "spo2"])
        self.assertIn("no reading arrived", s["notes"][0])

    def test_unpaired_cuff_can_be_paired_from_the_check(self):
        cuff = FakeCuff(paired=False)
        m = self.manager(cuff=cuff)
        m.begin()
        self.step(m, "cuff", "not_paired")
        time.sleep(0.6)  # longer than the wait for a reading: the clock only runs once the cuff is paired
        self.step(m, "cuff", "not_paired")
        m.pair_cuff()
        self.step(m, "cuff", "pairing")
        cuff.paired, cuff.state = True, "ready"
        self.step(m, "cuff", "waiting")
        self.assertTrue(wait_for(lambda: cuff.expected == 1))
        cuff.on_readings([self.reading()])
        self.step(m, "results")

    def test_skipping_everything_closes_the_check(self):
        m = self.manager(cuff=FakeCuff())
        m.begin()
        self.step(m, "cuff", "waiting")
        m.command("skip")
        self.assertTrue(wait_for(lambda: self.session(m) is None))
        self.assertEqual(self.toasts, ["No readings were taken"])

    def test_a_reading_taken_during_the_finger_step_is_used(self):
        cuff = FakeCuff()
        m = self.manager(ScriptedPulse([FINGER_NOT_READY] * 30 + [GOOD]), cuff=cuff)
        m.begin()
        self.step(m, "finger", "measuring")
        cuff.on_readings([self.reading(133)])
        self.step(m, "results")
        self.assertEqual(self.session(m)["results"][0]["systolic"], 133)

    def test_old_stored_readings_are_saved_but_are_not_this_checks_result(self):
        cuff = FakeCuff()
        m = self.manager(cuff=cuff)
        m.begin()
        self.step(m, "cuff", "waiting")
        cuff.on_readings([self.reading(140, minutes_ago=600), self.reading(150, minutes_ago=300)])
        self.assertEqual([b["systolic"] for b in self.api.of("BLOOD_PRESSURE")], [140, 150])
        self.step(m, "cuff", "waiting")  # still waiting for a fresh one
        self.assertIn("150/79 saved", self.toasts[-1])
        cuff.on_readings([self.reading(118)])
        self.step(m, "results")
        self.assertEqual(self.session(m)["results"][0]["systolic"], 118)

    def test_cuff_used_outside_a_check(self):
        cuff = FakeCuff()
        m = self.manager(cuff=cuff)
        cuff.on_readings([self.reading(118)])
        self.assertEqual(self.toasts, ["Blood pressure 118/79 saved"])
        cuff.on_readings([BloodPressureReading(186, 122)])  # no time, no pulse
        self.assertEqual(self.toasts[-1], "Blood pressure 186/122 saved - outside the normal range")
        body = self.api.of("BLOOD_PRESSURE")[-1]
        self.assertNotIn("pulse", body)
        self.assertEqual(m.snapshot()["latest"]["bloodPressure"]["flagged"], True)
        self.assertIsNone(m.snapshot()["latest"]["pulse"])  # the newest reading came without a pulse

    def test_nothing_is_saved_before_the_station_has_an_owner(self):
        self.claimed = False
        cuff = FakeCuff()
        self.manager(cuff=cuff)
        cuff.on_readings([self.reading()])
        self.assertEqual((self.api.reports, self.toasts), ([], []))


class Latest(VitalsCase):
    def test_server_and_local_readings_merge_by_time(self):
        m = self.manager(cuff=FakeCuff())
        m.apply_server(None)
        m.apply_server({"bloodPressure": {"systolic": 120, "diastolic": 80, "pulse": 64, "recordedAt": "2026-11-10T08:00:00.000Z", "flagged": False},
                        "heartRate": {"value": 77, "unit": "bpm", "recordedAt": "2026-11-10T09:00:00.000Z", "flagged": False},
                        "spo2": None, "temperature": None})
        latest = m.snapshot()["latest"]
        self.assertEqual((latest["bloodPressure"]["systolic"], latest["pulse"]["value"], latest["spo2"]), (120, 77, None))

        self.hw.cuff.on_readings([BloodPressureReading(131, 85, 90, taken_at=datetime.now(timezone.utc))])
        m.apply_server({"bloodPressure": {"systolic": 120, "diastolic": 80, "pulse": 64, "recordedAt": "2026-11-10T08:00:00.000Z", "flagged": False}})
        latest = m.snapshot()["latest"]
        self.assertEqual((latest["bloodPressure"]["systolic"], latest["pulse"]["value"]), (131, 90))  # ours is newer and not uploaded yet

        m.apply_server({"bloodPressure": {"systolic": 111, "diastolic": 70, "pulse": None, "recordedAt": "2999-01-01T00:00:00.000Z", "flagged": False}})
        self.assertEqual(m.snapshot()["latest"]["bloodPressure"]["systolic"], 111)
        m.reset()
        self.assertEqual(set(m.snapshot()["latest"].values()), {None})


class Limits(unittest.TestCase):
    def test_same_limits_as_the_server(self):
        """Mirrors evaluateVital() in api/src/services/vitals.ts."""
        bp = lambda s, d, p=None: out_of_range("bloodPressure", {"systolic": s, "diastolic": d, "pulse": p})  # noqa: E731
        one = lambda kind, v: out_of_range(kind, {"value": v})  # noqa: E731
        self.assertEqual([bp(179, 119), bp(180, 80), bp(150, 120), bp(89, 70), bp(120, 59), bp(90, 60)],
                         [None, "very high", "very high", "low", "low", None])
        self.assertEqual([bp(120, 80, 120), bp(120, 80, 121) is not None, bp(120, 80, 40), bp(120, 80, 39) is not None], [None, True, None, True])
        self.assertEqual([one("heartRate", v) for v in (39, 40, 120, 121)], ["low", None, None, "high"])
        self.assertEqual([one("spo2", v) for v in (89, 90, 100)], ["low", None, None])
        self.assertEqual([one("temperature", v) for v in (22.0, 31.0, 37.9, 38.0)], [None, None, None, "high"])


if __name__ == "__main__":
    unittest.main()
