"""Opt-in DSI backlight control for the Pi's 10-0045 touchscreen."""

import os
from pathlib import Path
import signal
import subprocess
import time


DEVICE = Path("/sys/class/backlight/10-0045")
POWER = DEVICE / "bl_power"
CONFIG = Path.home() / ".config/flighttracker/backlight"
RULE = "/etc/udev/rules.d/90-flighttracker-backlight.rules"
ON, OFF = "0", "4"


def is_night(hour):
    return hour >= 22 or hour < 8


def read_power():
    return POWER.read_text().strip()


def set_power(value, privileged=False):
    if privileged:
        subprocess.run(["sudo", "-n", "tee", str(POWER)], input=value + "\n",
                       text=True, stdout=subprocess.DEVNULL, check=True)
    else:
        POWER.write_text(value + "\n")
    if read_power() != value:
        raise RuntimeError(f"The kernel did not accept bl_power={value} on {DEVICE.name}.")


def apply_schedule(runtime, hour, wake=False):
    pending = runtime / "flighttracker-backlight-off"
    if wake:
        set_power(ON)
        pending.unlink(missing_ok=True)
    elif is_night(hour):
        if read_power() == ON:
            pending.touch(mode=0o600)
            set_power(OFF)
    elif pending.exists():
        set_power(ON)
        pending.unlink()


def test_panel():
    original = read_power()
    brightness = (DEVICE / "brightness").read_text().strip()
    maximum = (DEVICE / "max_brightness").read_text().strip()
    print(f"{DEVICE.name} before test: bl_power={original}, brightness={brightness}/{maximum}", flush=True)
    if original != ON:
        raise RuntimeError("The kernel already reports a blanked backlight. No settings changed.")
    privileged = not os.access(POWER, os.W_OK)
    if privileged:
        subprocess.run(["sudo", "-v"], check=True)
    print("Testing the backlight for five seconds. Keep this window open.", flush=True)
    # Defer a remote-shell hangup until the original power mode is restored.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM})
    try:
        set_power(OFF, privileged)
        print(f"During test: bl_power={read_power()}", flush=True)
        time.sleep(5)
    finally:
        try:
            set_power(original, privileged)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    print(f"After test: bl_power={read_power()}", flush=True)


def setup():
    if os.getuid() == 0:
        raise RuntimeError("Run setup as your normal Pi user. It prompts for sudo when needed.")
    test_panel()
    answer = input("Did the backlight go completely dark AND the picture return? "
                   "Type yes to enable the 22:00-08:00 schedule: ")
    if answer.strip().lower() != "yes":
        print("No changes made to the schedule or permissions.")
        return

    # Grant just this user access to this panel's power attribute at each
    # device creation. Neither the tracker nor its timer runs as root.
    uid = str(os.getuid())
    rule = (f'ACTION=="add", SUBSYSTEM=="backlight", KERNEL=="{DEVICE.name}", '
            f'RUN+="/usr/bin/chown {uid} {POWER}"\n')
    subprocess.run(["sudo", "tee", RULE], input=rule, text=True,
                   stdout=subprocess.DEVNULL, check=True)
    subprocess.run(["sudo", "udevadm", "control", "--reload"], check=True)
    subprocess.run(["sudo", "chown", uid, str(POWER)], check=True)
    if not os.access(POWER, os.W_OK):
        raise RuntimeError(f"Cannot write {POWER}. Schedule was not enabled.")

    repo = Path(__file__).resolve().parent
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    for name in ("flighttracker-display.service", "flighttracker-display.timer"):
        (units / name).write_bytes((repo / name).read_bytes())
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(DEVICE.name + "\n")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "flighttracker-display.timer"], check=True)
    print("Timer enabled for 22:00 to 08:00 local time.")
