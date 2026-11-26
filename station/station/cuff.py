"""
The A&D UA-651BLE blood pressure cuff, over Bluetooth Low Energy.

How the cuff behaves:
  * Pairing (once): hold its START button until the display shows "Pr". For about a minute it
    then lets a new partner pair with it.
  * After every measurement the cuff switches its Bluetooth on for a short while. Its paired
    partner connects, asks for "indications" of the Blood Pressure Measurement value, receives
    the reading(s), and the cuff hangs up by itself. Readings taken while the partner was away
    stay in the cuff's memory and are sent the next time.

So this module keeps a Bluetooth scan running in a background thread, connects whenever the
paired cuff shows up, and hands the decoded readings to the station.

It uses the `bleak` library (sudo apt install python3-bleak; Debian 13 ships 0.22).
The decoding functions are plain Python and unit-tested. The Bluetooth conversation follows the
Bluetooth "Blood Pressure Profile" and a known-working open-source driver for this cuff (obniz),
and tests/test_cuff.py runs it against a pretend cuff - but it has NOT YET BEEN TRIED ON THE REAL
CUFF. `python3 -m station.tools cuff listen` prints every step for the first real test.
"""
from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .hardware import PAIR_HELP, BloodPressureReading

NAME_PREFIX = "A&D_UA-651"  # the cuff advertises itself as "A&D_UA-651BLE_xxxxxx"

BLOOD_PRESSURE_SERVICE = "00001810-0000-1000-8000-00805f9b34fb"
MEASUREMENT = "00002a35-0000-1000-8000-00805f9b34fb"  # Blood Pressure Measurement (sent by indication)
DATE_TIME = "00002a08-0000-1000-8000-00805f9b34fb"  # the cuff's clock (A&D puts it in the blood pressure service)
AND_SERVICE = "233bf000-5a34-1b6d-975c-000d5690abe4"  # A&D's own extra service...
AND_COMMAND = "233bf001-5a34-1b6d-975c-000d5690abe4"  # ...and its command value
SEND_ALL_STORED = bytes([0x02, 0x00, 0xE1])  # "also send the readings I have not received yet"
FINISHED = bytes([0x02, 0x01, 0x03])  # "that is all, you may hang up"

MMHG_PER_KPA = 7.50062
OLDEST_READING = timedelta(days=30)  # stored readings older than this are not worth recording
CLOCK_SLACK = timedelta(minutes=10)


# ============================================================================ decoding (plain Python, unit-tested)
def decode_sfloat(raw: int) -> float | None:
    """A 16-bit "SFLOAT" (IEEE 11073): 4-bit exponent and 12-bit mantissa, both signed. None = not a number."""
    mantissa, exponent = raw & 0x0FFF, raw >> 12
    if mantissa in (0x07FF, 0x0800, 0x07FE, 0x0802, 0x0801):  # NaN, no result, +infinity, -infinity, reserved
        return None
    if mantissa >= 0x0800:
        mantissa -= 0x1000
    if exponent >= 0x8:
        exponent -= 0x10
    return mantissa * 10.0**exponent


def decode_measurement(data: bytes, tz: timezone | None = None) -> BloodPressureReading | None:
    """
    One Blood Pressure Measurement value:
        flags | systolic | diastolic | mean pressure | [time: year(2) month day hour minute second] |
        [pulse] | [user id] | [status(2)]
    The parts in [ ] are only there when their bit in `flags` is set. Pressures and pulse are SFLOATs.
    The cuff's clock has no time zone; `tz` says which one it was set in (default: this computer's).
    Returns None when the bytes do not hold a usable reading.
    """
    if len(data) < 7:
        return None
    flags = data[0]
    systolic, diastolic, mean = (decode_sfloat(int.from_bytes(data[i : i + 2], "little")) for i in (1, 3, 5))
    position = 7

    taken_at = None
    if flags & 0x02:
        if len(data) < position + 7:
            return None
        year, month, day, hour, minute, second = struct.unpack_from("<HBBBBB", data, position)
        try:
            local = datetime(year, month, day, hour, minute, second)
            taken_at = (local.replace(tzinfo=tz) if tz else local.astimezone()).astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            taken_at = None  # the cuff's clock was never set
        position += 7

    pulse = None
    if flags & 0x04:
        if len(data) >= position + 2:
            pulse = decode_sfloat(int.from_bytes(data[position : position + 2], "little"))
        position += 2
    if flags & 0x08:
        position += 1
    status = int.from_bytes(data[position : position + 2], "little") if flags & 0x10 and len(data) >= position + 2 else 0

    if systolic is None or diastolic is None:
        return None  # the cuff reports a failed measurement as "not a number"
    if flags & 0x01:  # the cuff is set to kPa
        systolic, diastolic = systolic * MMHG_PER_KPA, diastolic * MMHG_PER_KPA
        mean = mean * MMHG_PER_KPA if mean is not None else None
    if not (30 <= systolic <= 300 and 20 <= diastolic <= 200):
        return None
    names = {0x01: "bodyMoved", 0x02: "cuffLoose", 0x04: "irregularPulse", 0x20: "badPosition"}
    return BloodPressureReading(
        systolic=round(systolic),
        diastolic=round(diastolic),
        pulse=round(pulse) if pulse is not None and 20 <= pulse <= 250 else None,
        mean=round(mean) if mean is not None else None,
        taken_at=taken_at,
        flags={name: True for bit, name in names.items() if status & bit},
    )


def encode_date_time(when: datetime) -> bytes:
    """The 7 bytes the cuff's clock expects (local time)."""
    return struct.pack("<HBBBBB", when.year, when.month, when.day, when.hour, when.minute, when.second)


def fingerprint(reading: BloodPressureReading) -> str:
    stamp = reading.taken_at.strftime("%Y-%m-%dT%H:%M:%SZ") if reading.taken_at else "?"
    return f"{stamp}/{reading.systolic}/{reading.diastolic}/{reading.pulse}"


def sort_out(readings: list[BloodPressureReading], now: datetime, seen: list[str]) -> list[BloodPressureReading]:
    """
    Decide which readings from one Bluetooth session to keep (oldest first):
      * a reading with a believable time is kept once - `seen` remembers the ones already recorded,
        so nothing is saved twice if the cuff sends its memory again;
      * readings with no time, or an impossible one, cannot be dated. Only the last of them is kept
        and treated as "just now": it is the measurement that made the cuff call in.
    """
    kept: list[BloodPressureReading] = []
    undated: list[BloodPressureReading] = []
    for reading in readings:
        if reading.taken_at and now - OLDEST_READING <= reading.taken_at <= now + CLOCK_SLACK:
            key = fingerprint(reading)
            if key not in seen:
                seen.append(key)
                kept.append(reading)
        else:
            undated.append(reading)
    if undated:
        last = undated[-1]
        last.taken_at = None
        kept.append(last)
    del seen[:-60]  # the cuff stores 30 readings; remembering 60 is plenty
    kept.sort(key=lambda r: r.taken_at or now)
    return kept


# ============================================================================ the Bluetooth side
class CuffError(Exception):
    pass


def friendly(error: BaseException) -> str:
    text = str(error) or type(error).__name__
    lowered = text.lower()
    if "notready" in lowered or "not ready" in lowered or "powered" in lowered:
        return "Bluetooth is switched off on the Pi (try: sudo rfkill unblock bluetooth)"
    if "accessdenied" in lowered or "not authorized" in lowered or "permission" in lowered:
        return "No permission to use Bluetooth. Run:  sudo usermod -aG bluetooth $USER   then reboot"
    if "no bluetooth adapter" in lowered or "adapters found" in lowered:
        return "No Bluetooth adapter found on this computer"
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "The cuff did not answer in time"
    return text


def needs_pairing(error: BaseException) -> bool:
    lowered = str(error).lower()
    return any(word in lowered for word in ("authentication", "insufficient", "encryption", "not paired", "notpermitted", "not permitted"))


class BleCuff:
    """Listens for the paired cuff in a background thread. All Bluetooth work happens in that thread."""

    COOLDOWN_SECONDS = 8  # after a session the cuff may advertise a moment longer; do not connect again for nothing
    PAIR_RETRY_SECONDS = 2

    def __init__(self, file: Path):
        self.file = file
        try:
            saved = json.loads(file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            saved = {}
        self.address: str | None = saved.get("address")  # the one cuff we are paired with
        self.cuff_name: str | None = saved.get("name")
        self._seen: list[str] = list(saved.get("seen", []))
        self._state = "ready" if self.address else "not_paired"
        self._message = ""
        self._pair_until = 0.0
        self._closing = False
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self._on_readings: Callable[[list], None] = lambda readings: None
        self._on_event: Callable[[str, str], None] = lambda kind, message: None
        self.log: Callable[[str], None] = lambda text: print(f"[cuff] {text}")

    # ------------------------------------------------------------------ called by the station (any thread)
    def start(self, on_readings: Callable[[list], None], on_event: Callable[[str, str], None] | None = None) -> None:
        self._on_readings = on_readings
        if on_event:
            self._on_event = on_event
        self._thread = threading.Thread(target=self._thread_main, name="cuff", daemon=True)
        self._thread.start()

    def expect_reading(self) -> None:
        """The blood pressure step just opened. The real cuff needs no hint (the pretend one does)."""

    def request_pairing(self, seconds: float = 90) -> None:
        self._pair_until = time.time() + seconds
        self._set("pairing", PAIR_HELP)
        self._kick()

    def cancel_pairing(self) -> None:
        if self._pair_until:
            self._pair_until = 0.0
            self._set("ready" if self.address else "not_paired", "")
            self._kick()

    def forget(self) -> None:
        """Stop using the paired cuff (the next pairing starts fresh)."""
        self.address, self.cuff_name = None, None
        self._save()
        self._set("not_paired", "")
        self._kick()

    def status(self) -> dict:
        with self._lock:
            return {"state": self._state, "message": self._message, "paired": bool(self.address), "address": self.address}

    def close(self) -> None:
        self._closing = True
        self._kick()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)

    # ------------------------------------------------------------------ helpers
    def _set(self, state: str, message: str = "") -> None:
        with self._lock:
            changed = (state, message) != (self._state, self._message)
            self._state, self._message = state, message
        if changed and message:
            self.log(f"{state}: {message}")

    def _kick(self) -> None:
        loop, wake = self._loop, self._wake
        if loop and wake:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass  # the loop has already stopped

    def _save(self) -> None:
        self.file.write_text(json.dumps({"address": self.address, "name": self.cuff_name, "seen": self._seen}))

    async def _nap(self, seconds: float) -> None:
        """Sleep, but wake at once when the station asks for something (pairing, shutdown)."""
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    # ------------------------------------------------------------------ the background thread
    def _thread_main(self) -> None:
        try:
            import bleak  # noqa: F401
        except ImportError:
            self._set("error", "The Bluetooth library is missing. Run:  sudo apt install python3-bleak")
            return
        try:
            asyncio.run(self._main())
        except Exception as e:  # noqa: BLE001
            self._set("error", f"Bluetooth stopped: {friendly(e)}")

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        while not self._closing:
            try:
                if time.time() < self._pair_until:
                    await self._pair()
                elif self.address:
                    await self._listen()
                else:
                    self._set("not_paired", "")
                    await self._nap(3600)
            except Exception as e:  # noqa: BLE001 - Bluetooth has many ways to fail; never let one end the thread
                if needs_pairing(e):
                    self._set("needs_pairing", "The cuff refused the connection. Pair it again.")
                else:
                    self._set("error", friendly(e))  # shown on the touchscreen until the next try works
                await self._nap(10)

    async def _scan(self, wanted: Callable[[object, object], bool], keep_going: Callable[[], bool], seconds: float, state: str | None = None):
        """
        Scan until a device makes `wanted` true. Returns that device, or None (time up / told to stop).
        `state` is what to show once the scan is really running (so an old error message goes away).
        """
        from bleak import BleakScanner

        found: list = []

        def on_advertisement(device, advertisement) -> None:
            if not found and wanted(device, advertisement):
                found.append(device)

        scanner = BleakScanner(detection_callback=on_advertisement)
        await scanner.start()
        if state and self._state in ("error", "receiving", "ready", "not_paired"):
            self._set(state, "")
        try:
            end = time.time() + seconds
            while not found and not self._closing and keep_going() and time.time() < end:
                await asyncio.sleep(0.25)
        finally:
            await scanner.stop()
        return found[0] if found else None

    # ------------------------------------------------------------------ normal life: wait for the cuff, take its readings
    async def _listen(self) -> None:
        address = self.address.upper()
        device = await self._scan(
            lambda d, adv: d.address.upper() == address,
            keep_going=lambda: self.address is not None and time.time() >= self._pair_until,
            seconds=120,  # then the loop starts a fresh scan, which keeps long scans healthy
            state="ready",
        )
        if device is None:
            return
        self._set("receiving", "Receiving from the cuff…")
        try:
            raw = await self._receive(device)
        finally:
            if self._state == "receiving":
                self._set("ready", "")
        readings = [r for r in (decode_measurement(packet) for packet in raw) if r is not None]
        self.log(f"received {len(raw)} value(s), {len(readings)} usable")
        kept = sort_out(readings, datetime.now(timezone.utc), self._seen)
        self._save()
        if kept:
            try:
                self._on_readings(kept)
            except Exception as e:  # noqa: BLE001
                self.log(f"the station could not take the reading: {e}")
        await self._nap(self.COOLDOWN_SECONDS)

    async def _receive(self, device) -> list[bytes]:
        from bleak import BleakClient

        packets: list[bytes] = []
        hung_up = asyncio.Event()
        client = BleakClient(device, disconnected_callback=lambda _client: hung_up.set(), timeout=20.0)
        await client.connect()
        try:
            service = client.services.get_service(BLOOD_PRESSURE_SERVICE)
            if service is None:
                raise CuffError("this device has no blood pressure service")
            await self._best_effort_write(client, AND_SERVICE, AND_COMMAND, SEND_ALL_STORED, "ask for stored readings")
            await self._best_effort_write(client, BLOOD_PRESSURE_SERVICE, DATE_TIME, encode_date_time(datetime.now()), "set the cuff's clock")
            measurement = service.get_characteristic(MEASUREMENT)
            if measurement is None:
                raise CuffError("this device has no blood pressure measurement value")
            await client.start_notify(measurement, lambda _sender, data: packets.append(bytes(data)))
            # The cuff sends what it has and hangs up. Give up after 30 s, or 5 s after the last value.
            loop = asyncio.get_running_loop()
            end, last, count = loop.time() + 30, loop.time(), 0
            while not hung_up.is_set() and loop.time() < end:
                await asyncio.sleep(0.2)
                if len(packets) != count:
                    count, last = len(packets), loop.time()
                elif count and loop.time() - last > 5:
                    break
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - it has usually hung up already
                pass
        return packets

    async def _best_effort_write(self, client, service_uuid: str, characteristic_uuid: str, data: bytes, what: str) -> None:
        """Extras that help but are not essential: a failure is logged, never fatal."""
        try:
            service = client.services.get_service(service_uuid)
            characteristic = service.get_characteristic(characteristic_uuid) if service else None
            if characteristic is None:
                self.log(f"could not {what}: the cuff does not offer it")
                return
            await client.write_gatt_char(characteristic, data, response=True)
        except Exception as e:  # noqa: BLE001
            if needs_pairing(e):
                raise
            self.log(f"could not {what}: {friendly(e)}")

    # ------------------------------------------------------------------ pairing
    async def _pair(self) -> None:
        self._set("pairing", PAIR_HELP)
        try:
            device = await self._scan(
                lambda d, adv: (getattr(adv, "local_name", None) or d.name or "").startswith(NAME_PREFIX),
                keep_going=lambda: time.time() < self._pair_until,
                seconds=max(1.0, self._pair_until - time.time()),
            )
            if device is None:
                if self._pair_until and not self._closing:  # time ran out (not cancelled)
                    raise CuffError("No cuff found. Make sure its display shows “Pr”, then try again.")
                return
            self._set("pairing", "Cuff found. Pairing…")
            address = device.address
            if await self._forget_bond(address):
                # The Pi remembered an old pairing that the cuff has thrown away. Find the cuff again.
                device = await self._scan(lambda d, adv: d.address == address, lambda: True, 20)
                if device is None:
                    raise CuffError("The cuff stopped answering. Put it back in “Pr” mode and try again.")
            await self._pair_with(device)
        except Exception as e:  # noqa: BLE001
            self._pair_until = 0.0
            self._set("ready" if self.address else "not_paired", "")
            self._on_event("pair_failed", f"Could not pair the cuff: {friendly(e)}")
            return
        self._pair_until = 0.0
        self._set("ready", "")
        self._on_event("paired", "Blood pressure cuff paired")

    async def _pair_with(self, device) -> None:
        from bleak import BleakClient

        client = BleakClient(device, timeout=20.0)
        await client.connect()
        try:
            await self._pair_link(client)
            await self._best_effort_write(client, BLOOD_PRESSURE_SERVICE, DATE_TIME, encode_date_time(datetime.now()), "set the cuff's clock")
            await self._best_effort_write(client, AND_SERVICE, AND_COMMAND, FINISHED, "tell the cuff we are done")
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.address = device.address
        self.cuff_name = getattr(device, "name", None)
        self._seen = []
        self._save()

    async def _pair_link(self, client) -> None:
        """Ask the Pi's Bluetooth to pair. The cuff may have started pairing by itself: then wait and ask again."""
        for attempt in range(4):
            try:
                if await client.pair() is False:  # older bleak returns True/False, newer raises on failure
                    raise CuffError("the cuff refused to pair")
                return
            except CuffError:
                raise
            except Exception as e:  # noqa: BLE001
                text = str(e).lower().replace(" ", "")
                if attempt == 3 or not ("inprogress" in text or "alreadyexists" in text):
                    raise
                await asyncio.sleep(self.PAIR_RETRY_SECONDS)

    async def _forget_bond(self, address: str) -> bool:
        """Remove a pairing the Pi's Bluetooth still remembers for this cuff. True if there was one."""
        info = await self._bluetoothctl("info", address)
        if "Paired: yes" not in info and "Bonded: yes" not in info:
            return False
        await self._bluetoothctl("remove", address)
        return True

    async def _bluetoothctl(self, *args: str) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                "bluetoothctl", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL
            )
            out, _ = await asyncio.wait_for(process.communicate(), timeout=10)
            return out.decode(errors="replace")
        except (OSError, asyncio.TimeoutError):
            return ""
