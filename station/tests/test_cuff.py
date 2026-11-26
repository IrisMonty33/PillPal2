"""Blood pressure cuff: decoding the Bluetooth values, and the whole conversation against a pretend cuff."""
import asyncio
import json
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from station import cuff as cuff_module
from station.cuff import (
    AND_COMMAND,
    DATE_TIME,
    FINISHED,
    MEASUREMENT,
    SEND_ALL_STORED,
    BleCuff,
    decode_measurement,
    decode_sfloat,
    encode_date_time,
    sort_out,
)
from station.hardware import BloodPressureReading

UTC = timezone.utc
# flags 0x1E = time stamp + pulse + user id + status, in mmHg:
# 118/76, mean 90, taken 2026-11-10 13:05:09, pulse 70, user 1, status = body moved + irregular pulse
PACKET = bytes.fromhex("1E 7600 4C00 5A00 EA07 0B 0A 0D 05 09 4600 01 0500".replace(" ", ""))


class Decoding(unittest.TestCase):
    def test_sfloat(self):
        self.assertEqual(decode_sfloat(0x0076), 118)
        self.assertAlmostEqual(decode_sfloat(0xF0B0), 17.6)  # mantissa 176, exponent -1
        self.assertEqual(decode_sfloat(0x1005), 50)  # mantissa 5, exponent +1
        self.assertEqual(decode_sfloat(0x0FFE), -2)  # negative mantissa
        for special in (0x07FF, 0x0800, 0x07FE, 0x0802, 0x0801):
            self.assertIsNone(decode_sfloat(special))

    def test_full_measurement(self):
        r = decode_measurement(PACKET, tz=UTC)
        self.assertEqual((r.systolic, r.diastolic, r.mean, r.pulse), (118, 76, 90, 70))
        self.assertEqual(r.taken_at, datetime(2026, 11, 10, 13, 5, 9, tzinfo=UTC))
        self.assertEqual(r.flags, {"bodyMoved": True, "irregularPulse": True})

    def test_time_is_read_in_the_cuffs_time_zone(self):
        new_york_winter = timezone(timedelta(hours=-5))
        r = decode_measurement(PACKET, tz=new_york_winter)
        self.assertEqual(r.taken_at, datetime(2026, 11, 10, 18, 5, 9, tzinfo=UTC))

    def test_minimal_measurement_has_no_time_or_pulse(self):
        r = decode_measurement(bytes.fromhex("00 7800 5000 5A00".replace(" ", "")))
        self.assertEqual((r.systolic, r.diastolic, r.pulse, r.taken_at, r.flags), (120, 80, None, None, {}))

    def test_kilopascal_is_converted(self):
        r = decode_measurement(bytes.fromhex("01 B0F0 69F0 81F0".replace(" ", "")))  # 17.6 / 10.5 kPa
        self.assertEqual((r.systolic, r.diastolic, r.mean), (132, 79, 97))

    def test_unusable_values_are_rejected(self):
        self.assertIsNone(decode_measurement(b"\x00\x76"))  # too short
        self.assertIsNone(decode_measurement(bytes.fromhex("00 FF07 FF07 FF07".replace(" ", ""))))  # failed measurement = NaN
        self.assertIsNone(decode_measurement(bytes.fromhex("00 0A00 0500 0700".replace(" ", ""))))  # 10/5 is not a blood pressure
        self.assertIsNone(decode_measurement(bytes.fromhex("02 7600 4C00 5A00 EA07".replace(" ", ""))))  # time stamp cut off

    def test_a_clock_that_was_never_set_gives_no_time(self):
        r = decode_measurement(bytes.fromhex("02 7600 4C00 5A00 0000 00 00 00 00 00".replace(" ", "")), tz=UTC)
        self.assertEqual((r.systolic, r.taken_at), (118, None))

    def test_date_time_for_the_cuffs_clock(self):
        self.assertEqual(encode_date_time(datetime(2026, 11, 10, 13, 5, 9)), bytes.fromhex("EA070B0A0D0509"))


class SortingOut(unittest.TestCase):
    now = datetime(2026, 11, 10, 14, 0, 0, tzinfo=UTC)

    def reading(self, minutes_ago=None, systolic=120):
        when = self.now - timedelta(minutes=minutes_ago) if minutes_ago is not None else None
        return BloodPressureReading(systolic, 80, 70, taken_at=when)

    def test_nothing_is_recorded_twice(self):
        seen = []
        first = sort_out([self.reading(30), self.reading(5, 125)], self.now, seen)
        self.assertEqual([r.systolic for r in first], [120, 125])  # oldest first
        again = sort_out([self.reading(30), self.reading(5, 125), self.reading(1, 130)], self.now, seen)
        self.assertEqual([r.systolic for r in again], [130])

    def test_only_the_last_undated_reading_is_kept(self):
        ancient = BloodPressureReading(110, 70, taken_at=datetime(2010, 1, 1, tzinfo=UTC))
        kept = sort_out([ancient, self.reading(None, 121), self.reading(None, 122)], self.now, [])
        self.assertEqual([(r.systolic, r.taken_at) for r in kept], [(122, None)])

    def test_a_time_in_the_future_is_not_believed(self):
        kept = sort_out([self.reading(-120, 140)], self.now, [])
        self.assertEqual([(r.systolic, r.taken_at) for r in kept], [(140, None)])

    def test_memory_of_seen_readings_stays_small(self):
        seen = [f"old{i}" for i in range(100)]
        sort_out([self.reading(1)], self.now, seen)
        self.assertEqual(len(seen), 60)


# ---------------------------------------------------------------------------- a pretend `bleak` + cuff
class FakeDevice:
    def __init__(self, address, name):
        self.address, self.name = address, name


class FakeAdvertisement:
    def __init__(self, local_name):
        self.local_name = local_name


class FakeCharacteristic:
    def __init__(self, uuid):
        self.uuid = uuid


class FakeService:
    def __init__(self, uuids):
        self._uuids = uuids

    def get_characteristic(self, uuid):
        return FakeCharacteristic(uuid) if uuid in self._uuids else None


class FakeServices:
    def get_service(self, uuid):
        if uuid == cuff_module.BLOOD_PRESSURE_SERVICE:
            return FakeService({MEASUREMENT, DATE_TIME})
        if uuid == cuff_module.AND_SERVICE:
            return FakeService({AND_COMMAND})
        return None


class World:
    """What the pretend Bluetooth world contains; reset for every test."""

    advertising: list = []  # (device, advertisement) pairs currently "on the air"
    packets: list = []  # what the cuff sends once indications are on
    log: list = []  # everything the station did
    refuse = None  # an exception text start_notify should fail with
    pair_result = True
    pair_errors: list = []  # exception texts pair() raises before it finally works


class FakeScanner:
    def __init__(self, detection_callback=None, **_):
        self.callback, self.task = detection_callback, None

    async def start(self):
        async def emit():
            while True:
                for device, advertisement in list(World.advertising):
                    self.callback(device, advertisement)
                await asyncio.sleep(0.02)

        self.task = asyncio.ensure_future(emit())

    async def stop(self):
        self.task.cancel()


class FakeClient:
    def __init__(self, device, disconnected_callback=None, timeout=10.0, **_):
        self.device, self.on_disconnect, self.services = device, disconnected_callback, FakeServices()

    async def connect(self):
        World.log.append(("connect", self.device.address))

    async def pair(self):
        World.log.append(("pair",))
        if World.pair_errors:
            raise RuntimeError(World.pair_errors.pop(0))
        return World.pair_result

    async def write_gatt_char(self, characteristic, data, response=True):
        World.log.append(("write", characteristic.uuid, bytes(data)))

    async def start_notify(self, characteristic, callback):
        if World.refuse:
            raise RuntimeError(World.refuse)
        World.log.append(("indications", characteristic.uuid))

        async def send():
            for packet in World.packets:
                callback(characteristic, bytearray(packet))
                await asyncio.sleep(0.01)
            World.advertising.clear()  # the cuff hangs up and goes quiet
            if self.on_disconnect:
                self.on_disconnect(self)

        asyncio.ensure_future(send())

    async def disconnect(self):
        World.log.append(("disconnect",))


def wait_for(condition, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


class Conversation(unittest.TestCase):
    ADDRESS = "AA:BB:CC:DD:EE:FF"

    def setUp(self):
        World.advertising, World.packets, World.log, World.refuse, World.pair_result, World.pair_errors = [], [], [], None, True, []
        fake = types.ModuleType("bleak")
        fake.BleakScanner, fake.BleakClient = FakeScanner, FakeClient
        self._real = sys.modules.get("bleak")
        sys.modules["bleak"] = fake
        self.dir = tempfile.TemporaryDirectory()
        self.file = Path(self.dir.name) / "cuff.json"
        self.readings, self.events = [], []
        self.cuff = None

    def tearDown(self):
        if self.cuff:
            self.cuff.close()
        if self._real is not None:
            sys.modules["bleak"] = self._real
        else:
            sys.modules.pop("bleak", None)
        self.dir.cleanup()

    def start(self, paired):
        if paired:
            self.file.write_text(json.dumps({"address": self.ADDRESS, "name": "A&D_UA-651BLE_1234", "seen": []}))
        cuff = self.cuff = BleCuff(self.file)
        cuff.log = lambda text: None
        cuff.COOLDOWN_SECONDS = cuff.PAIR_RETRY_SECONDS = 0.05

        async def no_bluetoothctl(*args):
            World.log.append(("bluetoothctl", *args))
            return ""

        cuff._bluetoothctl = no_bluetoothctl
        cuff.start(self.readings.extend, lambda kind, message: self.events.append((kind, message)))
        return cuff

    def recent_packet(self, minutes_ago=1, systolic=118):
        when = datetime.now() - timedelta(minutes=minutes_ago)
        return bytes([0x06]) + bytes([systolic, 0, 76, 0, 90, 0]) + encode_date_time(when) + bytes([70, 0])

    def test_takes_readings_when_the_paired_cuff_calls_in(self):
        stored = [self.recent_packet(40, 121), self.recent_packet(1, 118)]
        World.packets = list(stored)
        World.advertising = [(FakeDevice(self.ADDRESS.lower(), "A&D_UA-651BLE_1234"), FakeAdvertisement("A&D_UA-651BLE_1234"))]
        cuff = self.start(paired=True)
        self.assertTrue(wait_for(lambda: len(self.readings) == 2), cuff.status())
        self.assertEqual([(r.systolic, r.diastolic, r.pulse) for r in self.readings], [(121, 76, 70), (118, 76, 70)])
        writes = [entry for entry in World.log if entry[0] == "write"]
        self.assertEqual(writes[0][1:], (AND_COMMAND, SEND_ALL_STORED))
        self.assertEqual(writes[1][1], DATE_TIME)
        self.assertEqual(len(writes[1][2]), 7)
        self.assertIn(("indications", MEASUREMENT), World.log)
        self.assertTrue(wait_for(lambda: cuff.status()["state"] == "ready"))

        # The cuff sends its memory again next time, plus one new reading: only the new one counts.
        World.packets = stored + [self.recent_packet(0, 127)]
        World.advertising = [(FakeDevice(self.ADDRESS, "A&D_UA-651BLE_1234"), FakeAdvertisement(None))]
        self.assertTrue(wait_for(lambda: len(self.readings) == 3), cuff.status())
        self.assertEqual(self.readings[-1].systolic, 127)
        self.assertEqual(len(json.loads(self.file.read_text())["seen"]), 3)

    def test_ignores_other_peoples_cuffs(self):
        World.packets = [self.recent_packet()]
        World.advertising = [(FakeDevice("11:22:33:44:55:66", "A&D_UA-651BLE_9999"), FakeAdvertisement("A&D_UA-651BLE_9999"))]
        self.start(paired=True)
        time.sleep(0.4)
        self.assertEqual((self.readings, [e for e in World.log if e[0] == "connect"]), ([], []))

    def test_pairing(self):
        cuff = self.start(paired=False)
        self.assertEqual(cuff.status()["state"], "not_paired")
        World.advertising = [
            (FakeDevice("99:99:99:99:99:99", "Some Headphones"), FakeAdvertisement("Some Headphones")),
            (FakeDevice(self.ADDRESS, None), FakeAdvertisement("A&D_UA-651BLE_1234")),
        ]
        cuff.request_pairing(5)
        self.assertTrue(wait_for(lambda: self.events), cuff.status())
        self.assertEqual(self.events[0][0], "paired")
        self.assertEqual(cuff.status()["paired"], True)
        self.assertEqual(json.loads(self.file.read_text())["address"], self.ADDRESS)
        self.assertIn(("pair",), World.log)
        writes = [entry[1:] for entry in World.log if entry[0] == "write"]
        self.assertEqual(writes[0][0], DATE_TIME)
        self.assertEqual(writes[1], (AND_COMMAND, FINISHED))
        self.assertEqual(self.readings, [])  # pairing itself records nothing

    def test_pairing_gives_up_when_no_cuff_shows_up(self):
        cuff = self.start(paired=False)
        cuff.request_pairing(0.3)
        self.assertEqual(cuff.status()["state"], "pairing")
        self.assertTrue(wait_for(lambda: self.events))
        self.assertEqual(self.events[0][0], "pair_failed")
        self.assertIn("No cuff found", self.events[0][1])
        self.assertEqual(cuff.status()["state"], "not_paired")

    def test_cancelling_pairing_is_quiet(self):
        cuff = self.start(paired=False)
        cuff.request_pairing(30)
        time.sleep(0.2)
        cuff.cancel_pairing()
        time.sleep(0.5)
        self.assertEqual((self.events, cuff.status()["state"]), ([], "not_paired"))

    def test_a_refused_pairing_is_reported(self):
        World.pair_result = False
        World.advertising = [(FakeDevice(self.ADDRESS, "A&D_UA-651BLE_1234"), FakeAdvertisement("A&D_UA-651BLE_1234"))]
        cuff = self.start(paired=False)
        cuff.request_pairing(5)
        self.assertTrue(wait_for(lambda: self.events))
        self.assertEqual(self.events[0][0], "pair_failed")
        self.assertFalse(cuff.status()["paired"])

    def test_pairing_that_the_cuff_started_itself_is_waited_for(self):
        World.pair_errors = ["[org.bluez.Error.InProgress] In Progress", "[org.bluez.Error.AlreadyExists] Already Exists"]
        World.advertising = [(FakeDevice(self.ADDRESS, "A&D_UA-651BLE_1234"), FakeAdvertisement("A&D_UA-651BLE_1234"))]
        cuff = self.start(paired=False)
        cuff.request_pairing(5)
        self.assertTrue(wait_for(lambda: self.events))
        self.assertEqual(self.events[0][0], "paired")
        self.assertEqual(len([e for e in World.log if e == ("pair",)]), 3)

    def test_an_old_pairing_on_the_pi_is_removed_first(self):
        World.advertising = [(FakeDevice(self.ADDRESS, "A&D_UA-651BLE_1234"), FakeAdvertisement("A&D_UA-651BLE_1234"))]
        cuff = self.start(paired=False)

        async def bluetoothctl(*args):
            World.log.append(("bluetoothctl", *args))
            return "Device AA:BB:CC:DD:EE:FF (public)\n\tPaired: yes\n\tBonded: yes\n" if args[0] == "info" else "Device has been removed"

        cuff._bluetoothctl = bluetoothctl
        cuff.request_pairing(5)
        self.assertTrue(wait_for(lambda: self.events))
        self.assertEqual(self.events[0][0], "paired")
        order = [e[:2] for e in World.log if e[0] in ("bluetoothctl", "connect", "pair")]
        self.assertEqual(order, [("bluetoothctl", "info"), ("bluetoothctl", "remove"), ("connect", self.ADDRESS), ("pair",)])

    def test_says_so_when_the_cuff_wants_pairing_again(self):
        World.refuse = "ATT error: 0x05 (Insufficient Authentication)"
        World.advertising = [(FakeDevice(self.ADDRESS, "A&D_UA-651BLE_1234"), FakeAdvertisement("A&D_UA-651BLE_1234"))]
        cuff = self.start(paired=True)
        self.assertTrue(wait_for(lambda: cuff.status()["state"] == "needs_pairing"), cuff.status())
        self.assertIn("Pair it again", cuff.status()["message"])

    def test_missing_bluetooth_library_is_explained(self):
        sys.modules["bleak"] = None  # makes `import bleak` fail
        cuff = self.start(paired=True)
        self.assertTrue(wait_for(lambda: cuff.status()["state"] == "error"))
        self.assertIn("python3-bleak", cuff.status()["message"])


if __name__ == "__main__":
    unittest.main()
