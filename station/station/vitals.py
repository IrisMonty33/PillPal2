"""
Vitals: the "Check vitals" flow on the touchscreen and the readings it produces.

  finger step   heart rate + blood oxygen from the finger sensor, skin temperature from the sensor next to it
  cuff step     blood pressure: the person presses START on the cuff and the reading arrives over Bluetooth
  results       everything that was measured, with anything out of range marked

Every reading is sent to the server (POST /device/vitals). The server stores it in the database,
shows it in the phone app and alerts the user and their caregivers when it is out of range.
Without a connection the readings wait in the same on-disk queue as the dose reports.
A blood pressure reading that arrives outside this flow (someone simply used the cuff) is saved too.

One background thread runs a check from start to finish; the touchscreen only reads `snapshot()`
and sends button presses to `command()`.
"""
from __future__ import annotations

import statistics
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable

from .api import Api
from .hardware import BloodPressureReading, Hardware, HardwareError, PulseSample

KINDS = ("bloodPressure", "heartRate", "spo2", "temperature")

# --- finger step
SAMPLES_PER_SECOND = 5
SAMPLES_NEEDED = 20  # good samples before the numbers are trusted (about 4 s of steady signal)
MIN_CONFIDENCE = 80  # the sensor's own 0-100 score for its heart-rate value
FINGER_WAIT_SECONDS = 25  # give up when no finger has been felt by then
FINGER_TOTAL_SECONDS = 60  # give up when the signal never steadies
TEMPERATURE_ONLY_SECONDS = 12  # how long to sample when there is no finger sensor
MIN_SKIN_C = 27.0  # below this the sensor is just measuring the room, so nothing is recorded
# --- cuff step
CUFF_WAIT_SECONDS = 240  # a measurement takes about a minute; allow for getting the cuff on
CUFF_STEP_LIMIT_SECONDS = 600
RESULTS_SHOW_SECONDS = 90


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """2026-11-10T13:05:09.120Z - the same shape the server uses, so the two can be compared as text."""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def out_of_range(kind: str, r: dict) -> str | None:
    """
    Why a reading needs attention, or None when it is fine. These are the same limits the server
    uses to send alerts (api/src/services/vitals.ts) - change both together.
    """
    if kind == "bloodPressure":
        s, d, p = r["systolic"], r["diastolic"], r.get("pulse")
        if s >= 180 or d >= 120:
            return "very high"
        if s < 90 or d < 60:
            return "low"
        if p is not None and (p > 120 or p < 40):
            return "pulse outside the normal range"
    elif kind == "heartRate":
        if r["value"] > 120:
            return "high"
        if r["value"] < 40:
            return "low"
    elif kind == "spo2":
        if r["value"] < 90:
            return "low"
    elif kind == "temperature":
        if r["value"] >= 38:  # skin temperature: cool is normal, only hot is flagged
            return "high"
    return None


def good_sample(sample: PulseSample) -> bool:
    return sample.finger and sample.confidence >= MIN_CONFIDENCE and 30 <= sample.heart_rate <= 220 and 70 <= sample.spo2 <= 100


class VitalsManager:
    def __init__(self, api: Api, hw: Hardware, toast: Callable[[str], None], paired_with_account: Callable[[], bool]):
        self.api, self.hw = api, hw
        self._toast = toast
        self._paired_with_account = paired_with_account
        self.lock = threading.RLock()
        self.latest: dict[str, dict | None] = {kind: None for kind in KINDS}
        self.session: dict | None = None

    # ======================================================================= setup
    @property
    def enabled(self) -> bool:
        return any(part is not None for part in (self.hw.pulse, self.hw.temperature, self.hw.cuff))

    def start(self) -> None:
        if self.hw.cuff is not None:
            self.hw.cuff.start(self._on_blood_pressure, lambda kind, message: self._toast(message))

    def reset(self) -> None:
        """The station now belongs to someone else: forget the previous person's numbers."""
        with self.lock:
            self.latest = {kind: None for kind in KINDS}
            self.session = None

    def apply_server(self, server: dict | None) -> None:
        """Latest readings from the sync payload. A newer reading taken here (not uploaded yet) wins."""
        if not server:
            return
        with self.lock:
            for kind in KINDS:
                theirs, ours = server.get(kind), self.latest[kind]
                if theirs and (ours is None or theirs["recordedAt"] >= ours["recordedAt"]):
                    self.latest[kind] = theirs

    # ======================================================================= buttons on the touchscreen
    def begin(self) -> None:
        """'Check vitals' was tapped."""
        if not self.enabled:
            self._toast("This station has no vitals sensors switched on")
            return
        with self.lock:
            if self.session is not None:
                return
            steps = []
            if self.hw.pulse is not None or self.hw.temperature is not None:
                steps.append("finger")
            if self.hw.cuff is not None:
                steps.append("cuff")
            steps.append("results")
            session = {
                "steps": steps,
                "step": steps[0],
                "command": None,
                "finger": {"state": "starting", "progress": 0.0, "message": "", "heartRate": None, "spo2": None},
                "cuff": {"state": "waiting", "message": "", "reading": None},
                "measured": {},  # kind -> result card
                "notes": [],  # things that could not be measured, for the results screen
                "closeAt": None,
            }
            self.session = session
        threading.Thread(target=self._run, args=(session,), name="vitals", daemon=True).start()

    def command(self, name: str) -> None:
        """cancel | done | skip | retry"""
        with self.lock:
            if self.session is None:
                return
            if name in ("cancel", "done"):
                self.session = None  # the check's thread notices and stops the sensors
            else:
                self.session["command"] = name

    def pair_cuff(self) -> None:
        if self.hw.cuff is None:
            self._toast("This station has no blood pressure cuff switched on")
        else:
            self.hw.cuff.request_pairing()

    def cancel_pairing(self) -> None:
        if self.hw.cuff is not None:
            self.hw.cuff.cancel_pairing()

    # ======================================================================= one check, start to finish
    def _alive(self, session: dict) -> bool:
        return self.session is session

    def _run(self, session: dict) -> None:
        try:
            if "finger" in session["steps"]:
                self._finger_step(session)
            if self._alive(session) and "cuff" in session["steps"]:
                self._cuff_step(session)
            if self._alive(session):
                self._results_step(session)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._toast(f"The vitals check stopped: {e}")
            with self.lock:
                if self._alive(session):
                    self.session = None

    # ----------------------------------------------------------------------- finger
    def _finger_step(self, session: dict) -> None:
        while self._alive(session):
            if self._measure_finger(session) != "failed":
                return
            # Failed: the screen offers Try again / Skip. Nobody there after 2 minutes? Close the check.
            end = time.monotonic() + 120
            while self._alive(session) and session["command"] not in ("retry", "skip"):
                if time.monotonic() > end:
                    with self.lock:
                        if self._alive(session):
                            self.session = None
                    return
                time.sleep(0.1)
            if session["command"] != "retry":
                return

    def _measure_finger(self, session: dict) -> str:
        """Returns done | failed | skipped | cancelled."""
        finger = session["finger"]
        pulse, thermometer = self.hw.pulse, self.hw.temperature
        with self.lock:
            session["command"] = None
            finger.update(state="starting", progress=0.0, message="", heartRate=None, spo2=None)

        def fail(message: str) -> str:
            with self.lock:
                finger.update(state="failed", message=message, progress=0.0)
            return "failed"

        good: list[PulseSample] = []
        temperatures: list[float] = []
        started = time.monotonic()
        next_temperature = 0.0
        finger_seen = False
        errors = 0
        try:
            if pulse is not None:
                try:
                    pulse.start()
                    self.hw.problems.pop("pulse_oximeter", None)
                except HardwareError as e:
                    self.hw.problems["pulse_oximeter"] = str(e)
                    return fail(f"The finger sensor is not answering. {e}")
            with self.lock:
                finger["state"] = "waiting"

            while True:
                if not self._alive(session):
                    return "cancelled"
                if session["command"] == "skip":
                    return "skipped"
                now = time.monotonic()
                elapsed = now - started

                if thermometer is not None and now >= next_temperature:  # once a second
                    next_temperature = now + 1
                    try:
                        temperatures.append(thermometer.read_celsius())
                        self.hw.problems.pop("skin_temperature", None)
                    except HardwareError as e:
                        self.hw.problems["skin_temperature"] = str(e)

                if pulse is None:
                    with self.lock:
                        finger.update(state="measuring", progress=min(1.0, elapsed / TEMPERATURE_ONLY_SECONDS))
                    if elapsed >= TEMPERATURE_ONLY_SECONDS:
                        break
                else:
                    try:
                        sample = pulse.read()
                        errors = 0
                    except HardwareError as e:
                        sample, errors = None, errors + 1
                        if errors >= 15:
                            self.hw.problems["pulse_oximeter"] = str(e)
                            return fail(f"The finger sensor stopped answering. {e}")
                    if sample is not None:
                        if sample.finger:
                            finger_seen = True
                            if good_sample(sample):
                                good.append(sample)
                            with self.lock:
                                finger.update(state="measuring", progress=min(1.0, len(good) / SAMPLES_NEEDED))
                                if good:
                                    finger.update(heartRate=round(good[-1].heart_rate), spo2=round(good[-1].spo2))
                        elif finger["state"] == "measuring":  # the finger was lifted: start over
                            good.clear()
                            with self.lock:
                                finger.update(state="waiting", progress=0.0, heartRate=None, spo2=None)
                    if len(good) >= SAMPLES_NEEDED:
                        break
                    if not finger_seen and elapsed > FINGER_WAIT_SECONDS:
                        return fail("No finger detected. Rest your fingertip flat on the sensor and try again.")
                    if elapsed > FINGER_TOTAL_SECONDS:
                        return fail("Could not get a steady reading. Keep your hand still and try again.")
                time.sleep(1 / SAMPLES_PER_SECOND)
        finally:
            if pulse is not None:
                pulse.stop()

        # --- work out the numbers and save them
        at = utcnow()
        skin = None
        if temperatures:
            recent = statistics.fmean(temperatures[-3:])
            skin = round(recent, 1) if recent >= MIN_SKIN_C else None
        if not good and skin is None:
            return fail("The temperature sensor did not feel any skin. Rest your finger on it and try again.")
        if good:
            heart = round(statistics.median(s.heart_rate for s in good))
            oxygen = round(statistics.median(s.spo2 for s in good))
            confidence = round(statistics.median(s.confidence for s in good))
            self._record(session, "heartRate", at, {"type": "HEART_RATE", "value": heart, "unit": "bpm", "meta": {"confidence": confidence, "sensor": "MAX32664"}})
            self._record(session, "spo2", at, {"type": "SPO2", "value": oxygen, "unit": "%", "meta": {"sensor": "MAX32664"}})
        if skin is not None:
            sensor = getattr(thermometer, "name", "unknown")  # which chip measured it: MLX90632, MAX30205 or simulated
            self._record(session, "temperature", at, {"type": "TEMPERATURE", "value": skin, "unit": "C", "meta": {"site": "skin", "sensor": sensor}})
        with self.lock:
            if thermometer is not None and skin is None:
                session["notes"].append("Skin temperature was not recorded: the sensor did not feel any skin.")
            finger.update(state="done", progress=1.0, message="")
        return "done"

    # ----------------------------------------------------------------------- cuff
    def _cuff_step(self, session: dict) -> None:
        cuff_view, cuff = session["cuff"], self.hw.cuff
        with self.lock:
            session["step"], session["command"] = "cuff", None
        deadline = time.monotonic() + CUFF_WAIT_SECONDS
        limit = time.monotonic() + CUFF_STEP_LIMIT_SECONDS
        hinted = False
        while self._alive(session):
            status = cuff.status()
            unpaired = not status["paired"] or status["state"] == "needs_pairing"
            now = time.monotonic()
            with self.lock:
                if cuff_view["reading"] is not None:
                    cuff_view["state"] = "done"
                    return
                if session["command"] == "skip":
                    cuff_view["state"] = "skipped"
                    return
                if now > deadline or now > limit:
                    cuff_view["state"] = "timeout"
                    session["notes"].append("Blood pressure: no reading arrived from the cuff.")
                    return
                cuff_view["message"] = status["message"]
                cuff_view["state"] = "pairing" if status["state"] == "pairing" else "not_paired" if unpaired else "waiting"
                cuff_view["secondsLeft"] = max(0, int(deadline - now))
            if unpaired or status["state"] == "pairing":
                deadline = now + CUFF_WAIT_SECONDS  # the wait for a reading starts once the cuff is paired
            elif not hinted:
                cuff.expect_reading()
                hinted = True
            time.sleep(0.25)

    def _on_blood_pressure(self, readings: list[BloodPressureReading]) -> None:
        """Called from the cuff's thread with one or more readings, oldest first."""
        if not self._paired_with_account():
            print("[vitals] blood pressure ignored: this station is not paired with an account yet")
            return
        now = utcnow()
        card, reading, at = None, None, now
        for reading in readings:
            at = reading.taken_at or now
            meta = {"cuff": "A&D UA-651BLE", **reading.flags}
            if reading.mean is not None:
                meta["mean"] = reading.mean
            body = {"type": "BLOOD_PRESSURE", "systolic": reading.systolic, "diastolic": reading.diastolic, "unit": "mmHg", "meta": meta}
            if reading.pulse is not None:
                body["pulse"] = reading.pulse
            card = self._record(None, "bloodPressure", at, body)
        if card is None or reading is None:
            return
        with self.lock:
            session = self.session
            recent = now - at < timedelta(minutes=15)
            if session is not None and session["step"] in ("finger", "cuff") and recent:
                session["cuff"]["reading"] = card  # the newest one is this check's blood pressure
                session["measured"]["bloodPressure"] = card
                return
        self._toast(f"Blood pressure {reading.systolic}/{reading.diastolic} saved" + (" - outside the normal range" if card["flagged"] else ""))

    # ----------------------------------------------------------------------- results
    def _results_step(self, session: dict) -> None:
        with self.lock:
            if session["measured"]:
                session["step"] = "results"
                session["closeAt"] = time.time() + RESULTS_SHOW_SECONDS
                return
            if self._alive(session):
                self.session = None
        self._toast("No readings were taken")  # (never call _toast while holding our lock - see Station.snapshot)

    # ======================================================================= saving a reading
    def _record(self, session: dict | None, kind: str, at: datetime, body: dict) -> dict:
        """Send one reading to the server, remember it as the latest of its kind, and return its result card."""
        body = {**body, "recordedAt": iso(at)}
        delivered = self.api.report("/device/vitals", body)
        reason = out_of_range(kind, body)
        if kind == "bloodPressure":
            entry = {"systolic": body["systolic"], "diastolic": body["diastolic"], "pulse": body.get("pulse")}
        else:
            entry = {"value": body["value"], "unit": body.get("unit")}
            if kind == "temperature":
                entry["site"] = "skin"
        entry.update(recordedAt=body["recordedAt"], flagged=reason is not None, source="DEVICE")
        card = {**entry, "kind": kind, "reason": reason, "queued": not delivered}
        with self.lock:
            current = self.latest[kind]
            if current is None or entry["recordedAt"] >= current["recordedAt"]:
                self.latest[kind] = entry
            if session is not None and self._alive(session):
                session["measured"][kind] = card
        print(f"[vitals] {kind}: {entry}" + ("" if delivered else "  (queued: server not reachable)"))
        return card

    # ======================================================================= what the screen shows
    def snapshot(self) -> dict:
        with self.lock:
            session = self.session
            if session is not None and session["closeAt"] and time.time() > session["closeAt"]:
                self.session = session = None
            latest = dict(self.latest)

            # One "pulse" tile: the finger sensor's heart rate or the cuff's pulse, whichever is newer.
            pulse = latest["heartRate"]
            pressure = latest["bloodPressure"]
            if pressure and pressure.get("pulse") is not None and (pulse is None or pressure["recordedAt"] > pulse["recordedAt"]):
                p = pressure["pulse"]
                pulse = {"value": p, "unit": "bpm", "recordedAt": pressure["recordedAt"], "flagged": p > 120 or p < 40}

            view = None
            if session is not None:
                view = {
                    "step": session["step"],
                    "steps": session["steps"],
                    "finger": dict(session["finger"]),
                    "cuff": {k: v for k, v in session["cuff"].items() if k != "reading"},
                    "results": [session["measured"][kind] for kind in KINDS if kind in session["measured"]],
                    "notes": list(session["notes"]),
                    "anyFlagged": any(card["flagged"] for card in session["measured"].values()),
                    "queued": any(card["queued"] for card in session["measured"].values()),  # waiting for the connection
                }
            return {
                "enabled": self.enabled,
                "parts": {
                    "finger": self.hw.pulse is not None,
                    "temperature": self.hw.temperature is not None,
                    "cuff": self.hw.cuff is not None,
                },
                "cuff": self.hw.cuff.status() if self.hw.cuff is not None else None,
                "latest": {"bloodPressure": pressure, "pulse": pulse, "spo2": latest["spo2"], "temperature": latest["temperature"]},
                "session": view,
            }
