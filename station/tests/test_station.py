"""The dose flow in core.py: automatic dispensing, "I took them", jams, time running out."""
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from station import core
from station.config import Config
from station.core import Station
from station.hardware import Hardware, HardwareError, SimScale


def at(minutes_from_now):
    moment = datetime.now(timezone.utc) + timedelta(minutes=minutes_from_now)
    return moment.isoformat().replace("+00:00", "Z")


def dose(dose_id, slot=1, quantity=1, due_minutes_ago=1, window_minutes=60, name=None):
    return {"id": dose_id, "medicationId": f"m{slot}", "medicationName": name or f"Med{slot}", "strength": "10 mg", "slotIndex": slot,
            "quantity": quantity, "scheduledAt": at(-due_minutes_ago), "windowEndsAt": at(-due_minutes_ago + window_minutes), "status": "SCHEDULED"}


def payload(doses, confirm=False, owner="u1", latest=None):
    return {
        "device": {"claimed": True, "name": "Test PillPal", "settings": {}, "timezone": "UTC"},
        "owner": {"id": owner, "firstName": "Vera", "timezone": "UTC", "requireTakenConfirmation": confirm} if owner else None,
        "slots": [{"index": i, "pillCount": 10, "capacity": 50, "medication": {"name": f"Med{i}", "strength": "10 mg"} if i <= 3 else None} for i in range(1, 6)],
        "upcomingDoses": doses, "recentDoses": [], "pendingCommands": [], "latestVitals": latest,
    }


class FakeApi:
    api_key = "pp_dev_test"

    def __init__(self):
        self.reports = []

    def report(self, path, body):
        self.reports.append((path, body))
        return True

    def pending_count(self):
        return 0

    def paths(self):
        return [path.replace("/device/doses/", "") for path, _ in self.reports]


class FakeMotors:
    """Counts what it is asked for; `jam` = slots that never release a pill; `extra` = slots that drop one too many."""

    def __init__(self, scale):
        self.scale, self.jam, self.extra, self.calls = scale, set(), set(), []

    def dispense(self, slot, quantity, timeout_s):
        self.calls.append((slot, quantity))
        if slot in self.jam:
            raise HardwareError(f"Slot {slot}: no pill detected (jam or empty)", counted=0)
        counted = quantity + (1 if slot in self.extra else 0)
        self.scale.grams += 0.5 * counted
        return counted

    def test_slot(self, slot):
        self.calls.append(("test", slot))

    def close(self):
        pass


class Beeper:
    def __init__(self):
        self.beeps = []

    def alert(self, seconds):
        self.beeps.append(seconds)

    def close(self):
        pass


class StationCase(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        for file in (core.DEVICE_FILE, core.CACHE_FILE, core.HANDLED_FILE):
            file.unlink(missing_ok=True)

    def station(self, doses, auto=True, confirm=False, scale=True):
        hw = Hardware()
        hw.modes["motors"] = "simulator"
        hw.scale = SimScale() if scale else None
        hw.motors = self.motors = FakeMotors(hw.scale or SimScale())
        hw.alerter = self.beeper = Beeper()
        self.api = FakeApi()
        station = Station(Config(auto_dispense=auto, alert_repeat_minutes=1), self.api, hw)
        station._apply_payload(payload(doses, confirm=confirm))
        return station

    def run_jobs(self, station):
        while not station.jobs.empty():
            _, job = station.jobs.get_nowait()
            job()

    def phase(self, station):
        alert = station.snapshot()["alert"]
        return alert["phase"] if alert else None


class AutoDispense(StationCase):
    def test_dispenses_by_itself_then_waits_for_i_took_them(self):
        s = self.station([dose("d1", slot=1, quantity=2), dose("d2", slot=2), dose("later", slot=3, due_minutes_ago=-30)])
        self.assertIsNone(self.phase(s))
        s._check_due()
        self.assertEqual(self.phase(s), "dispensing")  # nobody had to tap anything
        self.run_jobs(s)
        self.assertEqual(self.motors.calls, [(1, 2), (2, 1)])
        alert = s.snapshot()["alert"]
        self.assertEqual((alert["phase"], alert["auto"]), ("confirm", True))
        self.assertEqual([d["result"]["ok"] for d in alert["doses"]], [True, True])
        self.assertEqual(self.api.paths(), ["d1/dispensed", "d2/dispensed"])
        first = self.api.reports[0][1]
        self.assertEqual((first["detectedCount"], first["slotIndex"]), (2, 1))
        self.assertAlmostEqual(first["weightAfterGrams"] - first["weightBeforeGrams"], 1.0, delta=0.1)  # two 0.5 g pills landed
        self.assertEqual(len(self.beeper.beeps), 2)  # "it is time" and "your pills are waiting"
        self.assertEqual([x["pillCount"] for x in s.snapshot()["slots"][:2]], [8, 9])  # shown before the next sync

        s._check_due()  # one second later: nothing new happens, the screen just waits
        self.assertEqual((self.phase(s), len(self.motors.calls)), ("confirm", 2))
        s.confirm_taken()
        self.assertEqual(self.phase(s), "done")
        self.assertEqual(self.api.paths()[2:], ["d1/taken", "d2/taken"])
        s._check_due()
        self.assertEqual(len(self.motors.calls), 2)  # handled doses are never dispensed twice

    def test_survives_a_restart_without_dispensing_again(self):
        s = self.station([dose("d1")])
        s._check_due()
        self.run_jobs(s)
        again = Station(Config(auto_dispense=True), self.api, s.hw)  # same data folder, like after a power cut
        again._apply_payload(payload([dose("d1")]))
        again._check_due()
        self.assertEqual((again.alert, len(self.motors.calls)), (None, 1))

    def test_beeps_again_while_the_pills_wait_and_gives_up_when_time_is_up(self):
        s = self.station([dose("d1", due_minutes_ago=1, window_minutes=60)], confirm=True)
        s._check_due()
        self.run_jobs(s)
        self.assertEqual(self.phase(s), "confirm")
        beeps = len(self.beeper.beeps)
        s._check_due()
        self.assertEqual(len(self.beeper.beeps), beeps)  # not every second...
        s.alert["lastBeep"] -= 61
        s._check_due()
        self.assertEqual(len(self.beeper.beeps), beeps + 1)  # ...but again after alert_repeat_minutes

        s.alert["doseData"]["d1"]["windowEndsAt"] = at(-0.01)  # the dose's time window has just ended
        s._check_due()
        self.assertIsNone(s.alert)
        self.assertIn("Time is up", s.snapshot()["toast"])
        self.assertNotIn("d1/taken", self.api.paths())  # never confirmed: the server will mark it missed
        s._check_due()
        self.assertIsNone(s.alert)

    def test_no_scale_means_no_weights(self):
        s = self.station([dose("d1")], scale=False)
        s._check_due()
        self.run_jobs(s)
        self.assertEqual(sorted(self.api.reports[0][1]), ["detectedCount", "dispensedAt", "slotIndex"])

    def test_a_medication_that_is_not_in_the_dispenser(self):
        s = self.station([dose("bottle", slot=None, name="Insulin")])
        s._check_due()
        self.run_jobs(s)
        alert = s.snapshot()["alert"]
        self.assertEqual((alert["phase"], alert["doses"][0]["result"]["manual"], self.motors.calls), ("confirm", True, []))
        s.confirm_taken()
        self.assertEqual(self.api.paths(), ["bottle/taken"])

    def test_more_pills_than_asked_for_is_shown(self):
        s = self.station([dose("d1", slot=1, quantity=1)])
        self.motors.extra.add(1)
        s._check_due()
        self.run_jobs(s)
        result = s.snapshot()["alert"]["doses"][0]["result"]
        self.assertEqual((result["ok"], result["counted"], result["expected"]), (True, 2, 1))
        self.assertEqual(self.api.reports[0][1]["detectedCount"], 2)


class Jams(StationCase):
    def test_jam_is_reported_and_can_be_retried(self):
        s = self.station([dose("ok", slot=1), dose("stuck", slot=2)])
        self.motors.jam.add(2)
        s._check_due()
        self.run_jobs(s)
        alert = s.snapshot()["alert"]
        self.assertEqual(alert["phase"], "error")
        self.assertEqual([d["result"]["ok"] for d in alert["doses"]], [True, False])
        self.assertEqual(self.api.paths(), ["ok/dispensed", "stuck/failed"])
        self.assertIn("jam or empty", self.api.reports[1][1]["reason"])
        self.assertEqual(len(self.beeper.beeps), 2)  # it calls for help

        self.motors.jam.clear()  # someone cleared the jam and tapped "Try again"
        s.dispense_due(only_failed=True)
        self.run_jobs(s)
        self.assertEqual(self.motors.calls, [(1, 1), (2, 1), (2, 1)])  # only the failed one runs again
        self.assertEqual(self.phase(s), "confirm")
        self.assertEqual(self.api.paths()[2:], ["stuck/dispensed"])

    def test_closing_the_error_does_not_bring_it_back(self):
        s = self.station([dose("stuck", slot=2)])
        self.motors.jam.add(2)
        s._check_due()
        self.run_jobs(s)
        s.dismiss_alert()
        s._check_due()
        self.assertEqual((s.alert, len(self.motors.calls)), (None, 1))

    def test_broken_motors_fail_loudly_instead_of_pretending(self):
        from station.hardware import BrokenMotors

        s = self.station([dose("d1")])
        s.hw.motors = BrokenMotors("gpiozero is missing")
        s.hw.problems["motors"] = "gpiozero is missing"
        s._check_due()
        self.run_jobs(s)
        self.assertEqual((self.phase(s), self.api.paths()), ("error", ["d1/failed"]))
        self.assertIn("The motors are not working", self.api.reports[0][1]["reason"])
        self.assertEqual(s.snapshot()["problems"], {"motors": "gpiozero is missing"})


class TapToDispense(StationCase):
    def test_waits_for_a_tap_when_auto_dispense_is_off(self):
        s = self.station([dose("d1")], auto=False)
        s._check_due()
        self.assertEqual((self.phase(s), self.motors.calls, s.jobs.empty()), ("due", [], True))
        s.dispense_due()
        self.run_jobs(s)
        self.assertEqual((self.phase(s), s.snapshot()["alert"]["auto"]), ("done", False))  # the person is right there: no "I took them"

    def test_confirmation_setting_from_the_app_is_respected(self):
        s = self.station([dose("d1")], auto=False, confirm=True)
        s._check_due()
        s.dispense_due()
        self.run_jobs(s)
        self.assertEqual(self.phase(s), "confirm")

    def test_skip(self):
        s = self.station([dose("d1")], auto=False)
        s._check_due()
        s.skip_due()
        self.assertEqual((s.alert, self.api.paths()), (None, ["d1/skipped"]))

    def test_window_closes_before_anyone_taps(self):
        s = self.station([dose("d1", due_minutes_ago=1, window_minutes=60)], auto=False)
        s._check_due()
        s.payload["upcomingDoses"][0]["windowEndsAt"] = at(-0.01)
        s._check_due()
        self.assertIsNone(s.alert)
        self.assertIn("missed", s.snapshot()["toast"])


class Snapshot(StationCase):
    def test_carries_vitals_and_settings_for_the_screen(self):
        latest = {"bloodPressure": {"systolic": 120, "diastolic": 80, "pulse": 66, "recordedAt": "2026-11-10T08:00:00.000Z", "flagged": False},
                  "heartRate": None, "spo2": None, "temperature": None}
        s = self.station([])
        s._apply_payload(payload([], latest=latest))
        snap = s.snapshot()
        self.assertEqual((snap["mode"], snap["autoDispense"], snap["problems"], snap["hardware"]), ("ready", True, {}, "simulator"))
        self.assertEqual(snap["vitals"]["latest"]["bloodPressure"]["systolic"], 120)
        self.assertEqual(snap["vitals"]["latest"]["pulse"]["value"], 66)

    def test_a_new_owner_does_not_see_the_previous_persons_vitals(self):
        latest = {"bloodPressure": {"systolic": 120, "diastolic": 80, "pulse": 66, "recordedAt": "2026-11-10T08:00:00.000Z", "flagged": False}}
        s = self.station([])
        s._apply_payload(payload([], latest=latest))
        s._apply_payload(payload([], owner="someone-else"))
        self.assertIsNone(s.snapshot()["vitals"]["latest"]["bloodPressure"])

    def test_app_commands_use_the_scale_and_motors(self):
        s = self.station([])
        s.hw.scale.grams = 3.2
        done = []
        with mock.patch.object(self.api, "report", side_effect=lambda path, body: done.append((path, body)) or True):
            s._queue_command({"id": "c1", "type": "TARE_SCALE", "payload": {}})
            s._queue_command({"id": "c2", "type": "DISPENSE", "payload": {"slotIndex": 3, "quantity": 2}})
            s._queue_command({"id": "c3", "type": "TEST_SLOT", "payload": {"slotIndex": 4}})
            self.run_jobs(s)
        self.assertEqual([(path, body["success"]) for path, body in done], [(f"/device/commands/c{i}/complete", True) for i in (1, 2, 3)])
        self.assertEqual(done[1][1]["result"], {"detectedCount": 2})
        self.assertEqual(self.motors.calls, [(3, 2), ("test", 4)])
        self.assertLess(abs(s.hw.read_weight() - 1.0), 0.1)  # zeroed, then two pills landed


if __name__ == "__main__":
    unittest.main()
