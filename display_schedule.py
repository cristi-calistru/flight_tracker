"""Control only the Pi's DSI panel, independently of the receiver and kiosk."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def wlopm(socket, *args):
    return subprocess.run(
        ["wlopm", *args], env={**os.environ, "WAYLAND_DISPLAY": str(socket)},
        check=True, timeout=5, text=True, stdout=subprocess.PIPE,
    ).stdout


def find_panel(runtime):
    # A lingering user service or Pi Connect shell can lack WAYLAND_DISPLAY.
    for socket in sorted(runtime.glob("wayland-*")):
        if not socket.is_socket():
            continue
        try:
            outputs = wlopm(socket)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        for line in outputs.splitlines():
            match = re.fullmatch(r"(DSI-[0-9]+)\s+(on|off)", line.strip())
            if match:
                return socket, *match.groups()
    raise RuntimeError("No DSI output found. Check that the Labwc desktop is running and supports wlopm.")


def apply_schedule(runtime, hour, wake=False):
    # Only restore a screen we have requested to turn off. Keep the flag
    # across app updates and failed wake attempts, until the panel is on.
    pending = runtime / "flighttracker-display-off"
    night = not wake and (hour >= 22 or hour < 6)
    if not night and not wake and not pending.exists():
        return
    socket, output, state = find_panel(runtime)
    if night:
        if state == "on":
            pending.touch(mode=0o600)
            wlopm(socket, "--off", output)
        return
    if wake or state == "off":
        wlopm(socket, "--on", output)
    if wake or state == "on":
        pending.unlink(missing_ok=True)


def test_panel(runtime):
    socket, output, state = find_panel(runtime)
    if state != "on":
        raise RuntimeError(f"{output} is already off. Run with --wake first.")
    print(f"Switching {output} off for five seconds.", flush=True)
    try:
        wlopm(socket, "--off", output)
        time.sleep(5)
    finally:
        wlopm(socket, "--on", output)
    print("Check that the backlight went out and the picture returned.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="Try a five-second off/on cycle")
    mode.add_argument("--wake", action="store_true", help="Turn the DSI panel on now")
    args = parser.parse_args()
    runtime = Path(os.getenv("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        if args.test:
            test_panel(runtime)
        else:
            apply_schedule(runtime, time.localtime().tm_hour, args.wake)
    except FileNotFoundError:
        sys.exit("Install wlopm with sudo apt install wlopm.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
