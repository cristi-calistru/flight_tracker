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


def find_panel(runtime, target=None):
    # A lingering user service or Pi Connect shell can lack WAYLAND_DISPLAY.
    for socket in sorted(runtime.glob("wayland-*")):
        if not socket.is_socket():
            continue
        try:
            outputs = wlopm(socket)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        panels = []
        for line in outputs.splitlines():
            match = re.fullmatch(r"(DSI-[0-9]+)\s+(on|off)", line.strip())
            if match and (not target or target == match[1]):
                panels.append(match.groups())
        if panels:
            # A Pi with two DSI connectors can list the unused one first.
            output, state = max(panels, key=lambda panel: panel[1] == "on")
            return socket, output, state
    raise RuntimeError("No DSI output found. Check that the Labwc desktop is running and supports wlopm.")


def apply_schedule(runtime, hour, wake=False):
    # The reported mode can be stale. Always send the first off and wake
    # commands, and remember which connector to wake across timer runs.
    pending = runtime / "flighttracker-display-off"
    night = not wake and (hour >= 22 or hour < 6)
    if not night and not wake and not pending.exists():
        return
    target, attempts = None, 0
    if pending.exists():
        # Older installations used an empty flag file.
        target, _, count = pending.read_text().partition(" ")
        attempts = int(count or 0)
    socket, output, state = find_panel(runtime, target)
    if night:
        if state == "on" or not target or attempts:
            pending.write_text(f"{output} -1")  # Retry if the command fails.
            wlopm(socket, "--off", output)
            pending.write_text(f"{output} 0")
        return

    # Retry an unconfirmed wake twice, without continually forcing the
    # screen on all day if the compositor always reports "off".
    if wake or attempts <= 0 or state == "off":
        wlopm(socket, "--on", output)
    if wake or state == "on" or attempts >= 2:
        pending.unlink(missing_ok=True)
    else:
        pending.write_text(f"{output} {max(0, attempts) + 1}")


def report_panel(socket, phase):
    try:
        modes = ", ".join(wlopm(socket).splitlines())
    except (OSError, subprocess.SubprocessError) as error:
        modes = str(error)
    print(f"{phase} ({socket.name}): {modes}", flush=True)


def test_panel(runtime):
    socket, output, state = find_panel(runtime)
    print(f"Testing {output}. Wayland initially reports {state}.", flush=True)
    backlights = [device.name for device in Path("/sys/class/backlight").glob("*")]
    print("Linux backlight devices:", ", ".join(backlights) or "none", flush=True)
    report_panel(socket, "Before test")
    if state == "off":
        wlopm(socket, "--on", output)
        time.sleep(1)
    print(f"Switching {output} off for five seconds.", flush=True)
    try:
        wlopm(socket, "--off", output)
        deadline = time.monotonic() + 5
        report_panel(socket, "After off request")
        time.sleep(max(0, deadline - time.monotonic()))
    finally:
        wlopm(socket, "--on", output)
    time.sleep(1)
    report_panel(socket, "After wake request")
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
