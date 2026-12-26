# Flight Tracker

A Raspberry Pi display that plots aircraft received by a USB ADS-B receiver. The Pi reads the local `readsb` feed; the desktop preview uses simulated flights and is not used on the Pi.

## What you need

- Raspberry Pi 3 or newer with Raspberry Pi OS Desktop 64-bit (at least 1 GB RAM for Chromium kiosk).
- Display connected to the Pi, NESDR Mini receiver, and antenna.
- Wi-Fi access for initial setup. The kiosk includes a local Wi-Fi setup screen for reconnecting later.

## 1. Install Raspberry Pi OS and set up Wi-Fi

Use Raspberry Pi Imager on your computer. Choose **Raspberry Pi OS (64-bit) with desktop**, set a hostname, create a username and password, and enter your Wi-Fi name and password. Raspberry Pi's [official kiosk guide](https://www.raspberrypi.com/tutorials/how-to-use-a-raspberry-pi-in-kiosk-mode/) recommends Raspberry Pi OS 64-bit Desktop for this kind of Chromium kiosk.

Insert the card, connect the display and receiver, power on, and finish the first-run setup. Ensure **Desktop Auto Login** is enabled, set the Pi's timezone to your region, and turn **Screen Blanking** off in Control Centre → Display (or `sudo raspi-config` → Display Options → Screen Blanking).

Sign in to Raspberry Pi Connect on the Pi using its taskbar Connect icon, and allow Remote Shell access. From your computer, open [connect.raspberrypi.com](https://connect.raspberrypi.com/), select the Pi under **Devices**, then choose **Connect via → Remote shell**. You can also use **Screen sharing** and open Terminal on the Pi. See the [Raspberry Pi Connect guide](https://www.raspberrypi.com/documentation/services/connect.html) if the device is not listed.

Run the commands below in the Pi Connect remote shell or in Terminal from screen sharing.

## 2. Install the ADS-B receiver decoder

The app reads `/run/readsb/aircraft.json`, produced locally by `readsb`. It does not get live aircraft from a website. If you do not already have a decoder installed, install readsb on the Pi connected to the SDR using its [automatic installation guide](https://github.com/wiedehopf/adsb-scripts/wiki/Automatic-installation-for-readsb). The guide's current command is:

```sh
sudo bash -c "$(wget -O - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
sudo reboot
```

This installer replaces/removes other local ADS-B decoders. Do not run it if another service is already using the receiver.

Check that readsb is running and its feed exists:

```sh
sudo systemctl status readsb --no-pager
ls -l /run/readsb/aircraft.json
head -c 200 /run/readsb/aircraft.json
```

The file should contain JSON with a current `now` field and an `aircraft` list. If the list is empty, check the antenna, receiver service, and feed before continuing.

## 3. Install the app and its packages

Run on the Pi:

```sh
sudo apt update
sudo apt install -y git python3 libjs-leaflet chromium curl util-linux wtype network-manager wget
mkdir -p "$HOME/.local/share/flighttracker"
git clone https://github.com/cristi-calistru/flight_tracker.git "$HOME/.local/share/flighttracker/repo"
cd "$HOME/.local/share/flighttracker/repo"
python3 -B server.py --import-aircraft
```

The server uses Python's standard library; no `pip` packages or Node.js are needed on the Pi. Importing the offline aircraft registry requires internet access. Raspberry Pi OS desktop uses Labwc autostart, and `wtype` supports the existing on-device browser and shutdown controls. See the [Raspberry Pi kiosk guide](https://www.raspberrypi.com/tutorials/how-to-use-a-raspberry-pi-in-kiosk-mode/).

Check that NetworkManager's `nmcli` is installed for the Wi-Fi setup screen:

```sh
command -v nmcli
```

Current Raspberry Pi OS desktop images use NetworkManager. If `nmcli` is missing, connect through the desktop wireless menu or `sudo raspi-config` before proceeding. See [Raspberry Pi Wi-Fi configuration](https://www.raspberrypi.com/documentation/computers/configuration.html).

## 4. Enable the app server and weekly GitHub updates

```sh
cd "$HOME/.local/share/flighttracker/repo"
mkdir -p "$HOME/.config/systemd/user" "$HOME/.local/bin" "$HOME/.config/labwc"
install -m 644 flighttracker.service flighttracker-update.service flighttracker-update.timer "$HOME/.config/systemd/user/"
install -m 755 flighttracker-kiosk.sh "$HOME/.local/bin/flighttracker-kiosk"
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now flighttracker.service flighttracker-update.timer
```

The timer checks GitHub every Sunday at midnight in the Pi's local time. It catches up if the Pi was off at midnight and retries if internet is temporarily unavailable. A successful update restarts the app server and kiosk browser so the new interface loads immediately.

Check the services:

```sh
systemctl --user status flighttracker.service --no-pager
systemctl --user list-timers flighttracker-update.timer
curl -I http://localhost:8765/flighttracker/
```

## 5. Start fullscreen at boot

Add the launcher to Labwc's autostart (this command will not add a duplicate):

```sh
autostart="$HOME/.config/labwc/autostart"
touch "$autostart"
grep -Fq 'flighttracker-kiosk' "$autostart" || printf '\n"$HOME/.local/bin/flighttracker-kiosk" &\n' >> "$autostart"
chmod +x "$HOME/.local/bin/flighttracker-kiosk"
sudo reboot
```

After the desktop starts, Chromium opens the app fullscreen and reopens it if its window closes. If Wi-Fi disconnects, Chromium shows only a fullscreen **Connect to Wi-Fi** screen with network scan and password fields. The radar opens again after Wi-Fi connects. Press **Escape** on a keyboard to exit the kiosk for debugging; it stays closed until the next reboot.

The receiver server reads live aircraft from readsb and records detections independently of the browser. Flight Tracker can be opened from another device on the same network at `http://flighttracker.local:8765/flighttracker/`.

The aircraft legend includes size/type symbols, helicopters, gliders, airships, balloons, drones, satellites, ground vehicles, and a standard fallback for other aircraft. ADS-B category codes help classify models absent from the local model list. FlightRadar24 also groups aircraft types by approximate size rather than assigning a unique icon to every model or registration; its published legend includes ground vehicles, hot-air balloons, drones, and satellites.

## 6. Optional overnight screen schedule

The optional timer targets 22:00 to 06:00 in the Pi's local time. Flight logging, readsb, the Flightradar24 feeder and weekly updates run independently.

### Pi with a 10-0045 backlight

If `ls /sys/class/backlight` lists `10-0045`, use the [Linux backlight power control](https://docs.kernel.org/6.4/admin-guide/abi-stable.html#symbols-under-sys-class) directly. In Raspberry Pi Connect Remote Shell, run these commands as your normal Pi user. Keep the shell open and watch the screen.

```sh
systemctl --user start flighttracker-update.service
cd "$HOME/.local/share/flighttracker/repo"
python3 display_schedule.py --setup-backlight
```

Enter your Pi password if sudo prompts. Setup switches the backlight off for five seconds and restores its previous power setting. The brightness value stays unchanged. The Linux driver can report a successful change even when the panel stays lit.

- If the light goes out completely and the picture returns, type `yes`. This installs and enables the timer. If it is already between 22:00 and 06:00, the screen will go dark again.
- If the light stays on, press Enter to decline. Keep the output for diagnostics. No timer or permission changes are installed.
- If the picture fails to return, use another Pi Connect Remote Shell to run `echo 0 | sudo tee /sys/class/backlight/10-0045/bl_power`.

After confirmation, setup grants the current user write access to this panel's `bl_power` file. It installs `/etc/udev/rules.d/90-flighttracker-backlight.rules` to reapply that permission on boot. The timer runs as your user. The file `~/.config/flighttracker/backlight` selects the direct control method. No Wayland power commands are used in this mode.

### Other DSI panels using Wayland

Use this alternative only for panels without the 10-0045 interface. [wlopm](https://manpages.debian.org/trixie/wlopm/wlopm.1.en.html) requires compositor support.

From Raspberry Pi Connect Remote Shell, run a five-second test while you can see the screen. Keep the shell open until the picture returns. Check that the time shown by `date` is correct.

```sh
systemctl --user start flighttracker-update.service
sudo apt update
sudo apt install -y wlopm
cd "$HOME/.local/share/flighttracker/repo"
date
python3 display_schedule.py --test
```

If Wayland reports the screen is already off, the test first sends a wake request, then tries the full off/on cycle. The printed modes are software reports. Check the panel itself.

Only enable the timer if the backlight actually goes out and the picture returns. Some panels keep their backlight powered even with the video output off.

```sh
cd "$HOME/.local/share/flighttracker/repo"
install -m 644 flighttracker-display.service flighttracker-display.timer "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now flighttracker-display.timer
systemctl --user list-timers flighttracker-display.timer
```

### Managing either schedule

The timer checks at startup and every minute. After an overnight reboot, the panel may light briefly while the desktop starts. If the screen wakes early it will go off again at the next check. To disable the schedule and wake the screen, run

```sh
systemctl --user disable --now flighttracker-display.timer
python3 "$HOME/.local/share/flighttracker/repo/display_schedule.py" --wake
```

For diagnostics, run `journalctl --user -u flighttracker-display.service -n 20 --no-pager`.

To remove the direct backlight permission after disabling the timer and waking the screen, run

```sh
sudo rm -f /etc/udev/rules.d/90-flighttracker-backlight.rules
sudo udevadm control --reload
sudo chown root /sys/class/backlight/10-0045/bl_power
rm -f "$HOME/.config/flighttracker/backlight"
```

## Troubleshooting

- **Waiting for receiver:** run `sudo systemctl status readsb --no-pager` and check `/run/readsb/aircraft.json`. App logs: `journalctl --user -u flighttracker.service -f`.
- **Chromium does not open:** check `systemctl --user status flighttracker.service --no-pager`, `command -v chromium`, and the Labwc autostart file.
- **Wi-Fi scan is empty:** press **Scan again** or type the SSID. A keyboard can also access Raspberry Pi OS wireless settings or `sudo raspi-config`.
- **Update timer:** `systemctl --user status flighttracker-update.timer`; update logs: `journalctl --user -u flighttracker-update.service`.
- **Run an update now:** `systemctl --user start flighttracker-update.service`.

The log, registry, and other local data stay under `~/.local/share/flighttracker/`, outside the Git checkout. The app groups repeat detections into a flight log entry until 30 minutes pass without a detection and keeps seven days of position cells for its heatmap.

## Desktop preview and tests

On a computer with Python 3, run `python -B preview.py` and open [http://127.0.0.1:8766/flighttracker/](http://127.0.0.1:8766/flighttracker/). The preview uses simulated traffic; only the Pi server reads the receiver.

Run the tests with `node --test aircraft.test.mjs` and `python3 -B -m unittest discover -p '*_test.py'`.

## Location, routes and photos

The Pi checks for an existing readsb receiver position, then a browser fix with reported accuracy within 1 km if permission was already granted locally. Otherwise the map uses approximate IP location. No manual position is required. The map, focus radius, sunrise and sunset calculations, and log use the same centre.

Routes are estimates. When the primary lookup fails or conflicts with observations, the app checks [VRS standing data](https://github.com/adsblol/vrs-standing-data) using just the callsign. Multi-stop results from that source are skipped. The tracker checks the operational callsign, airport coordinates, track and approach or departure conditions as aircraft move. Implausible matches are hidden. Older log entries without recorded callsigns at the observed position will have blank airport codes until they age out after 24 hours.

The tracker tries registration photos before showing a labelled example. It can recover missing registrations by querying ADSBdb with the aircraft address. Photo lookups use the registration, aircraft address or model. Image filters use metadata and cannot detect every mislabelled photo.

## Data sources

- [tar1090-db](https://github.com/wiedehopf/tar1090-db) for the offline aircraft registry and [OpenFlights](https://openflights.org/data) (ODbL) for callsign-prefix operator names.
- [ADSBdb](https://www.adsbdb.com/) for callsign route lookups by David Taylor and Jim Mason. Coverage varies. [Operator logos](https://github.com/Jxck-S/airline-logos) are the marks of their owners.
- [Planespotters.net](https://www.planespotters.net/), [Airport-Data](https://airport-data.com/api/doc/) and [Wikimedia Commons](https://commons.wikimedia.org/) for photo lookups.
- Esri World Topographic Map for the Standard basemap and RainViewer for precipitation radar.
