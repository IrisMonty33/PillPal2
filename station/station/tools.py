"""
Try one part of the station at a time (run these from the station folder, on the Pi):

  python3 -m station.tools check                 every part: is it there, what does it read?
  python3 -m station.tools i2c                   list the chips answering on the I2C wires
  python3 -m station.tools motor 1               turn slot 1's servo for a second   (--seconds 2  --reverse)
  python3 -m station.tools beams                 watch the break beams for 20 s (wave a finger through each)
  python3 -m station.tools dispense 1            release one pill from slot 1 and count it   (--quantity 2)
  python3 -m station.tools buzz                  beep + vibrate
  python3 -m station.tools scale                 show the weight for 10 s
  python3 -m station.tools scale tare            empty tray = zero
  python3 -m station.tools scale calibrate 100   after tare, with a known 100 g weight on the tray
  python3 -m station.tools finger                live heart rate / oxygen for 30 s
  python3 -m station.tools temp                  live skin temperature for 10 s
  python3 -m station.tools cuff pair             pair the blood pressure cuff (hold START until "Pr")
  python3 -m station.tools cuff listen           wait for the cuff and print what it sends
  python3 -m station.tools cuff forget           forget the paired cuff

Stop the station first so the two do not fight over the pins:   sudo systemctl stop pillpal-station
(start it again afterwards with:  sudo systemctl start pillpal-station)

With "hardware": "simulator" in config.json the same commands run against the pretend parts.
"""
from __future__ import annotations

import argparse
import sys
import time
import urllib.request

from .config import PARTS, load_config
from .hardware import BrokenMotors, HardwareError, SimMotors, make_hardware

KNOWN_CHIPS = {0x2A: "NAU7802 (scale amplifier)", 0x55: "MAX32664 (finger sensor hub)", 0x57: "MAX30101 on its own (PillPal expects it behind a MAX32664 hub at 0x55)"}
KNOWN_CHIPS.update({a: "MLX90632 (infrared temperature sensor)" for a in (0x3A, 0x3B)})
KNOWN_CHIPS.update({a: "MAX30205 (temperature) - or another chip in the 0x48-0x4F range" for a in range(0x48, 0x50)})
KNOWN_CHIPS.update({0x40: "PCA9685 (servo board)", 0x70: "PCA9685 again - the servo board also answers on this second address (normal)"})


def station_is_running(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1).read()
        return True
    except OSError:
        return False


def countdown(seconds: float):
    """Yield about 5 times a second until `seconds` have passed (Ctrl+C stops early)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        yield
        time.sleep(0.2)


# ---------------------------------------------------------------------------- commands
def cmd_check(cfg, hw, args) -> int:
    print(f'PillPal hardware check   ("hardware": "{cfg.hardware}" in config.json)\n')
    bad = 0
    for part in PARTS:
        mode, problem, detail = hw.modes[part], hw.problems.get(part), ""
        try:
            if problem or mode == "off":
                pass
            elif part == "motors":
                detail = "servo board answers, 5 break beams, buzzer ready" if mode == "pi" else "pretend motors"
            elif part == "scale":
                counts = hw.scale.read_counts() if hasattr(hw.scale, "read_counts") else None
                grams = hw.scale.read_grams()
                raw = f"   (raw {counts:.0f})" if counts is not None else ""
                detail = f"{grams:.2f} g{raw}" if grams is not None else f"answers{raw}, but NOT CALIBRATED yet -> scale tare, then scale calibrate <grams>"
            elif part == "pulse_oximeter":
                detail = f"hub firmware {hw.pulse.version()}" if hasattr(hw.pulse, "version") else "pretend finger sensor"
            elif part == "skin_temperature":
                detail = f"{hw.temperature.read_celsius():.1f} °C"
                chip = getattr(hw.temperature, "chip", None)  # the real sensor found on the wires (the pretend one has none)
                detail += f"   ({chip.NAME} at I2C address 0x{chip.address:02X})" if chip else ""
            elif part == "blood_pressure":
                status = hw.cuff.status()
                detail = f"paired with {status['address']}" if status["paired"] else "NOT PAIRED yet -> cuff pair"
        except HardwareError as e:
            problem = str(e)
        bad += bool(problem)
        print(f"  {part:<17} {mode:<10} {'PROBLEM: ' + problem if problem else ('-' if mode == 'off' else 'OK   ' + detail)}")
    print("\nEverything that is switched on answered." if not bad else f"\n{bad} part(s) need attention (see above).")
    return 1 if bad else 0


def cmd_i2c(cfg, hw, args) -> int:
    from .pi_i2c import I2CBus, Thermometer

    bus = I2CBus(int(cfg.i2c["bus"]))
    found = [a for a in range(0x08, 0x78) if bus.present(a)]
    print(f"Chips answering on I2C bus {cfg.i2c['bus']}:")
    for address in found:
        print(f"  0x{address:02X}  {KNOWN_CHIPS.get(address, 'unknown')}")
    if not found:
        print("  none - check the SDA (GPIO2) / SCL (GPIO3) wires, 3.3 V and ground")
    # Where each part is expected. The temperature sensor can be at several addresses, depending on which sensor it is.
    expected = {"servo board": [cfg.address("servos")], "scale": [cfg.address("scale")], "finger sensor": [cfg.address("pulse")],
                "temperature": Thermometer.places(cfg.address("temperature"))}
    for name, places in expected.items():
        if not any(address in found for address in places):
            *most, last = (f"0x{address:02X}" for address in places)
            print(f"  missing: {name} (expected at {', '.join(most) + ' or ' if most else ''}{last})")
    return 0


def need_real_motors(hw) -> bool:
    if isinstance(hw.motors, SimMotors):
        print('The motors are pretend ("simulator"), so there is nothing to move. Set "hardware": "pi" on the Raspberry Pi.')
        return False
    if isinstance(hw.motors, BrokenMotors) or hw.motors is None:
        print(f"The motors are not working: {hw.problems.get('motors', 'switched off in config.json')}")
        return False
    return True


def cmd_motor(cfg, hw, args) -> int:
    if not need_real_motors(hw):
        return 1
    print(f"Slot {args.slot}: turning {'backwards' if args.reverse else 'forwards'} for {args.seconds} s (pills may come out)")
    motors = hw.motors
    try:
        motors._run(args.slot, -1 if args.reverse else +1)
        time.sleep(args.seconds)
    finally:
        motors._stop(args.slot)
    print('Stopped. Wrong direction? Set that slot to true in "motor" -> "reverse" in config.json.')
    return 0


def cmd_beams(cfg, hw, args) -> int:
    if not need_real_motors(hw):
        return 1
    motors = hw.motors
    for counter in motors.counters.values():
        counter.reset()
        counter.active = True
    print(f"Watching the break beams for {args.seconds:.0f} s. Pass a finger or a pill through each one.")
    print("  slot:      " + "        ".join(str(s) for s in range(1, 6)))
    last = None
    try:
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            state = tuple((motors.beam_blocked(s), motors.counters[s].count) for s in range(1, 6))
            if state != last:
                print("  " + "  ".join(f"{'BLOCKED' if blocked else 'clear  '}{count:>2}" for blocked, count in state))
                last = state
            time.sleep(0.01)
    except KeyboardInterrupt:
        pass
    print("Each beam should read 'clear' at rest and count up by one per pass.")
    print('All BLOCKED at rest? The receivers work the other way round: set "beam_active_low": false under "motor".')
    return 0


def cmd_dispense(cfg, hw, args) -> int:
    print(f"Dispensing {args.quantity} pill(s) from slot {args.slot}…")
    before = hw.read_weight()
    try:
        counted = hw.dispense(args.slot, args.quantity, cfg.dispense_timeout_seconds)
    except HardwareError as e:
        print(f"FAILED: {e}   (pills counted before it gave up: {e.counted})")
        return 1
    after = hw.read_weight()
    print(f"Done: the break beam counted {counted} pill(s).")
    if before is not None and after is not None:
        print(f"Tray weight: {before:.2f} g -> {after:.2f} g  ({after - before:+.2f} g)")
    return 0


def cmd_buzz(cfg, hw, args) -> int:
    if hw.alerter is None:
        print("There is no buzzer (the motors part is off or not working).")
        return 1
    print(f"Beeping for {args.seconds} s…")
    hw.alert(args.seconds)
    time.sleep(args.seconds + 0.5)
    return 0


def cmd_scale(cfg, hw, args) -> int:
    if hw.scale is None:
        print('There is no scale ("scale" is off in config.json).')
        return 1
    try:
        if args.action == "tare":
            input("Empty the tray, then press Enter…")
            hw.scale.tare()
            print("Zero point saved." + ("" if getattr(hw.scale, "calibrated", True) else "  Next: python3 -m station.tools scale calibrate <grams>"))
        elif args.action == "calibrate":
            if args.grams is None:
                print("Say how heavy the known weight is, e.g.:  python3 -m station.tools scale calibrate 100")
                return 1
            if not hasattr(hw.scale, "calibrate"):
                print("The pretend scale needs no calibration.")
                return 0
            input(f"Put the {args.grams:g} g weight on the tray, then press Enter…")
            factor = hw.scale.calibrate(args.grams)
            print(f"Saved: {factor:.1f} counts per gram. Check it: the weight now reads {hw.scale.read_grams():.2f} g")
        else:
            print("Weight for 10 s (Ctrl+C to stop):")
            for _ in countdown(10):
                grams = hw.scale.read_grams()
                raw = f"   raw {hw.scale.read_counts(4):.0f}" if hasattr(hw.scale, "read_counts") else ""
                print(f"  {'not calibrated' if grams is None else f'{grams:8.2f} g'}{raw}")
    except HardwareError as e:
        print(f"FAILED: {e}")
        return 1
    return 0


def cmd_finger(cfg, hw, args) -> int:
    if hw.pulse is None:
        print('There is no finger sensor ("pulse_oximeter" is off in config.json).')
        return 1
    try:
        hw.pulse.start()
        print(f"Rest a fingertip on the sensor. Showing readings for {args.seconds:.0f} s (Ctrl+C to stop).")
        print("  status 3 = finger detected; trust the numbers once confidence is 80 or more\n")
        for _ in countdown(args.seconds):
            sample = hw.pulse.read()
            if sample is not None:
                print(f"  heart {sample.heart_rate:5.1f} bpm   oxygen {sample.spo2:5.1f} %   confidence {sample.confidence:3d}   status {sample.status}")
    except HardwareError as e:
        print(f"FAILED: {e}")
        return 1
    finally:
        hw.pulse.stop()
    return 0


def cmd_temp(cfg, hw, args) -> int:
    if hw.temperature is None:
        print('There is no temperature sensor ("skin_temperature" is off in config.json).')
        return 1
    try:
        print(f"Temperature for {args.seconds:.0f} s (rest a fingertip on the sensor and watch it rise):")
        for i, _ in enumerate(countdown(args.seconds)):
            if i % 5 == 0:
                celsius = hw.temperature.read_celsius()
                # The infrared sensor also knows its own temperature: about the room's, whatever is in front of it.
                own = getattr(getattr(hw.temperature, "chip", None), "own_celsius", None)
                print(f"  {celsius:.2f} °C" + (f"   (the sensor itself: {own:.1f} °C)" if own is not None else ""))
    except HardwareError as e:
        print(f"FAILED: {e}")
        return 1
    return 0


def cmd_cuff(cfg, hw, args) -> int:
    cuff = hw.cuff
    if cuff is None:
        print('There is no blood pressure cuff ("blood_pressure" is off in config.json).')
        return 1
    if args.action == "forget":
        cuff.forget()
        print("Forgotten. Pair again with:  python3 -m station.tools cuff pair")
        return 0
    if args.action == "status":
        print(cuff.status())
        return 0

    events: list[tuple[str, str]] = []

    def on_readings(readings) -> None:
        for r in readings:
            when = r.taken_at.astimezone().strftime("%Y-%m-%d %H:%M:%S") if r.taken_at else "just now"
            extra = f"   {', '.join(r.flags)}" if r.flags else ""
            print(f"  READING  {r.systolic}/{r.diastolic} mmHg   pulse {r.pulse}   taken {when}{extra}")
        events.append(("reading", ""))

    cuff.start(on_readings, lambda kind, message: (print(f"  {message}"), events.append((kind, message))))
    try:
        if args.action == "pair":
            print('Hold the START button on the cuff until its display shows "Pr". Looking for it (90 s)…')
            cuff.request_pairing(90)
            end = time.monotonic() + 100
            while time.monotonic() < end and not any(kind in ("paired", "pair_failed") for kind, _ in events):
                time.sleep(0.2)
            status = cuff.status()
            if status["state"] == "error":
                print(f"  Bluetooth problem: {status['message']}")
            return 0 if any(kind == "paired" for kind, _ in events) else 1
        # listen
        if not cuff.status()["paired"]:
            print("No cuff is paired yet. Run:  python3 -m station.tools cuff pair")
            return 1
        print(f"Listening for the cuff for {args.seconds:.0f} s. Take a measurement now (press START on the cuff).")
        cuff.expect_reading()
        last = None
        end = time.monotonic() + args.seconds
        while time.monotonic() < end and not any(kind == "reading" for kind, _ in events):
            status = cuff.status()
            if (status["state"], status["message"]) != last:
                last = (status["state"], status["message"])
                print(f"  [{status['state']}] {status['message']}".rstrip())
            time.sleep(0.2)
        if not any(kind == "reading" for kind, _ in events):
            print("No reading arrived. The cuff only sends when a measurement finishes without an error.")
            return 1
        return 0
    except KeyboardInterrupt:
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m station.tools", description="Try one part of the PillPal station at a time.")
    parser.add_argument("--force", action="store_true", help="run even though the station seems to be running")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="every part: is it there, what does it read?")
    sub.add_parser("i2c", help="list the chips answering on the I2C wires")
    p = sub.add_parser("motor", help="turn one slot's servo")
    p.add_argument("slot", type=int, choices=range(1, 6))
    p.add_argument("--seconds", type=float, default=1.0)
    p.add_argument("--reverse", action="store_true")
    p = sub.add_parser("beams", help="watch the break beams")
    p.add_argument("--seconds", type=float, default=20)
    p = sub.add_parser("dispense", help="release pills from a slot and count them")
    p.add_argument("slot", type=int, choices=range(1, 6))
    p.add_argument("--quantity", type=int, default=1)
    p = sub.add_parser("buzz", help="beep + vibrate")
    p.add_argument("--seconds", type=float, default=2)
    p = sub.add_parser("scale", help="show the weight / tare / calibrate")
    p.add_argument("action", nargs="?", choices=("read", "tare", "calibrate"), default="read")
    p.add_argument("grams", nargs="?", type=float)
    p = sub.add_parser("finger", help="live heart rate and oxygen")
    p.add_argument("--seconds", type=float, default=30)
    p = sub.add_parser("temp", help="live skin temperature")
    p.add_argument("--seconds", type=float, default=10)
    p = sub.add_parser("cuff", help="pair / listen / forget / status")
    p.add_argument("action", choices=("pair", "listen", "forget", "status"))
    p.add_argument("--seconds", type=float, default=180)
    args = parser.parse_args(argv)

    cfg = load_config()
    if station_is_running(cfg.local_port) and not args.force:
        print("The station is running and is using the pins. Stop it first:")
        print("    sudo systemctl stop pillpal-station        (on a laptop: press Ctrl+C in the terminal running npm start)")
        print("then run this again. (Start the station afterwards with: sudo systemctl start pillpal-station)")
        return 2

    if args.command == "i2c":
        try:
            return cmd_i2c(cfg, None, args)
        except HardwareError as e:
            print(f"FAILED: {e}")
            return 1

    hw = make_hardware(cfg)
    try:
        return {
            "check": cmd_check, "motor": cmd_motor, "beams": cmd_beams, "dispense": cmd_dispense, "buzz": cmd_buzz,
            "scale": cmd_scale, "finger": cmd_finger, "temp": cmd_temp, "cuff": cmd_cuff,
        }[args.command](cfg, hw, args)
    except KeyboardInterrupt:
        return 130
    finally:
        hw.close()


if __name__ == "__main__":
    sys.exit(main())
