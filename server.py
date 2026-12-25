"""Serve the kiosk and record aircraft directly from the local readsb feed."""

import csv
import gzip
import html
import io
import ipaddress
import json
import math
import mimetypes
import os
import re
import sqlite3
import signal
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from contextlib import closing, nullcontext
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

APP = Path(__file__).resolve().parent
STATE = Path(os.getenv("FLIGHTTRACKER_STATE", Path.home() / ".local/share/flighttracker"))
FEED = Path(os.getenv("FLIGHTTRACKER_FEED", "/run/readsb/aircraft.json"))
LEAFLET = Path("/usr/share/javascript/leaflet")
WEEK = 7 * 86400
HEX = re.compile(r"~?[0-9a-f]{6}")
TAIL = re.compile(r"[A-Z0-9.-]{2,20}")
AIRPORT = re.compile(r"[A-Z]{4}")
CALLSIGN = re.compile(r"[A-Z0-9]{2,10}")
SNAPSHOT = {"now": 0, "aircraft": []}


def device_keyboard():
    local = Path.home() / ".local/bin/wtype"
    return str(local) if os.access(local, os.X_OK) else shutil.which("wtype")


def device_controls_available():
    return sys.platform == "linux" and bool(device_keyboard())


def wifi_connected():
    try:
        result = subprocess.run(["nmcli", "-t", "-f", "TYPE,STATE", "device"],
                                capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split(":", 1) == ["wifi", "connected"] for line in result.stdout.splitlines())


def split_nmcli_row(line):
    fields, field, escaped = [], [], False
    for char in line:
        if escaped:
            field.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(field))
            field = []
        else:
            field.append(char)
    if escaped:
        field.append("\\")
    fields.append("".join(field))
    return fields


def wifi_networks():
    result = subprocess.run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "yes"],
                            capture_output=True, text=True, timeout=15, check=True)
    networks = {}
    for line in result.stdout.splitlines():
        fields = split_nmcli_row(line)
        if len(fields) != 3 or not fields[0]:
            continue
        ssid, signal, security = fields
        networks[ssid] = {"ssid": ssid, "signal": int(signal) if signal.isdigit() else 0,
                          "security": security or "Open network"}
    return sorted(networks.values(), key=lambda network: (-network["signal"], network["ssid"].casefold()))


def connect_wifi(ssid, password):
    password_bytes = password.encode("utf-8") if isinstance(password, str) else b""
    if (not isinstance(ssid, str) or not ssid or len(ssid.encode("utf-8")) > 32 or
            not isinstance(password, str) or len(password_bytes) > 64 or "\x00" in ssid + password or
            (password and not (8 <= len(password_bytes) <= 63 or
                               (len(password_bytes) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", password))))):
        raise ValueError("Invalid Wi-Fi credentials")
    command = ["nmcli", "--wait", "35", "device", "wifi", "connect", ssid]
    if password:
        command.extend(["password", password])
    subprocess.run(command, capture_output=True, timeout=40, check=True)


def kiosk_browser(args, profile):
    # Chromium can rewrite /proc/cmdline as a single process-title string.
    command = " ".join(args)
    return (bool(re.search(rf"(?:^| ){re.escape(profile)}(?: |$)", command)) and
            not re.search(r"(?:^| )--type=", command))


def open_source_link(url):
    parsed = urlsplit(url)
    hosts = {"openstreetmap.org", "www.openstreetmap.org", "esri.com", "www.esri.com",
             "www.rainviewer.com", "rainviewer.com", "commons.wikimedia.org",
             "www.planespotters.net", "planespotters.net", "airport-data.com", "en.wikipedia.org"}
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username or
            parsed.password or parsed.port not in (None, 443) or len(url) > 4096):
        raise ValueError("Unsupported source link")
    if not device_controls_available():
        raise OSError("Device controls are not installed")
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "browser.log").open("a") as log:
        process = subprocess.Popen(["chromium", "--new-window", "--start-maximized", "--no-first-run",
                          "--noerrdialogs", "--password-store=basic", "--ozone-platform=wayland",
                          f"--user-data-dir={Path.home() / '.config/flighttracker-links'}", url],
                         env={**os.environ, "WAYLAND_DISPLAY": os.getenv("WAYLAND_DISPLAY", "wayland-0")},
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    threading.Thread(target=process.wait, daemon=True).start()


def device_action(action):
    runtime = Path(os.getenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if action == "shutdown":
        if not device_controls_available():
            raise OSError("Device controls are not installed")
        # Open the desktop's native confirmation menu in its active session.
        # The web service never receives elevated shutdown privileges.
        existing = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "pishutdown"],
                                  capture_output=True, timeout=3)
        if existing.returncode != 0:
            subprocess.run([device_keyboard(), "-M", "ctrl", "-M", "alt",
                            "-k", "Delete", "-m", "alt", "-m", "ctrl"], check=True, timeout=5,
                           env={**os.environ, "XDG_RUNTIME_DIR": str(runtime),
                                "WAYLAND_DISPLAY": os.getenv("WAYLAND_DISPLAY", "wayland-0")})
    elif action == "exit":
        (runtime / "flighttracker-kiosk.stop").touch(mode=0o600)
        profile = f"--user-data-dir={Path.home() / '.config/flighttracker-browser'}"
        for process in Path("/proc").iterdir():
            if not process.name.isdigit():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                args = (process / "cmdline").read_bytes().decode().split("\0")
                if kiosk_browser(args, profile):
                    os.kill(int(process.name), signal.SIGTERM)
            except (OSError, UnicodeDecodeError):
                continue
    else:
        raise ValueError("Unknown device action")


def connect(name="sightings.sqlite"):
    db = sqlite3.connect(STATE / name, timeout=8)
    db.row_factory = sqlite3.Row
    return db


def init():
    STATE.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as db, db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS aircraft (
                hex TEXT PRIMARY KEY, first INTEGER, last INTEGER,
                registration TEXT, model TEXT, operator TEXT
            );
            CREATE TABLE IF NOT EXISTS sightings (
                id INTEGER PRIMARY KEY, hex TEXT, first INTEGER, last INTEGER, callsign TEXT
            );
            CREATE INDEX IF NOT EXISTS sightings_hex ON sightings(hex, id DESC);
            CREATE INDEX IF NOT EXISTS sightings_last ON sightings(last DESC);
            CREATE TABLE IF NOT EXISTS traffic (
                bucket INTEGER, hex TEXT, lat INTEGER, lon INTEGER,
                PRIMARY KEY(bucket, hex, lat, lon)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS photos (
                hex TEXT PRIMARY KEY, registration TEXT, photo TEXT
            );
            CREATE TABLE IF NOT EXISTS photo_attempts (
                hex TEXT PRIMARY KEY, registration TEXT, attempted INTEGER
            );
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(traffic)")}
        for field, kind in (("callsign", "TEXT"), ("track", "REAL"), ("altitude", "REAL"), ("rate", "REAL")):
            if field not in columns:
                db.execute(f"ALTER TABLE traffic ADD COLUMN {field} {kind}")
        # Discard old photo references once when quality filters change.
        photo_policy = "3"
        policy = db.execute("SELECT value FROM metadata WHERE key='photo_policy'").fetchone()
        if not policy or policy["value"] != photo_policy:
            db.execute("DELETE FROM photos")
            db.execute("DELETE FROM photo_attempts")
            db.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('photo_policy', ?)", (photo_policy,))


def import_aircraft():
    """Build the offline registry in a new file, then swap it into service."""
    STATE.mkdir(parents=True, exist_ok=True)
    temp = STATE / "registry.tmp.sqlite"
    temp.unlink(missing_ok=True)
    url = "https://raw.githubusercontent.com/wiedehopf/tar1090-db/csv/aircraft.csv.gz"
    with closing(sqlite3.connect(temp)) as db, db:
        db.execute("CREATE TABLE registry (hex TEXT PRIMARY KEY, registration TEXT, model TEXT, flags TEXT, description TEXT, operator TEXT) WITHOUT ROWID")
        with urlopen(url, timeout=30) as source, gzip.open(source, "rt", encoding="utf-8", errors="replace") as lines:
            db.executemany(
                "INSERT OR REPLACE INTO registry VALUES (?, ?, ?, ?, ?, ?)",
                ((row[0].lower(), row[1], row[2], row[3], row[4], row[6])
                 for row in csv.reader(lines, delimiter=";") if len(row) >= 7 and HEX.fullmatch(row[0].lower())),
            )
        count = db.execute("SELECT count(*) FROM registry").fetchone()[0]
        if count < 1000:
            raise ValueError("Aircraft registry is incomplete")
        db.execute("CREATE TABLE airlines (code TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID")
        airlines_url = "https://raw.githubusercontent.com/jpatokal/openflights/master/data/airlines.dat"
        with urlopen(airlines_url, timeout=20) as source, io.TextIOWrapper(source, encoding="utf-8", errors="replace") as lines:
            db.executemany("INSERT OR IGNORE INTO airlines VALUES (?, ?)",
                           ((row[4], row[1]) for row in csv.reader(lines)
                            if len(row) >= 8 and row[7] == "Y" and re.fullmatch(r"[A-Z]{3}", row[4])))
    temp.replace(STATE / "registry.sqlite")
    print(f"Imported {count:,} offline aircraft records")


def position(plane):
    return (isinstance(plane.get("lat"), (int, float)) and -90 <= plane["lat"] <= 90
            and isinstance(plane.get("lon"), (int, float)) and -180 <= plane["lon"] <= 180
            and plane.get("seen_pos", 999) <= 15)


def distance_km(lat1, lon1, lat2, lon2):
    radians = math.pi / 180
    dlat = (lat2 - lat1) * radians
    dlon = ((lon2 - lon1 + 180) % 360 - 180) * radians
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1 * radians) * math.cos(lat2 * radians) * math.sin(dlon / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(a)))


def flight_log(db, since, lat, lon, radius, offset=0):
    lat, lon = float(lat), float(lon)
    if not math.isfinite(lat) or not math.isfinite(lon) or abs(lat) > 90 or abs(lon) > 180:
        raise ValueError("Invalid coordinates")
    radius = float(radius)
    if not math.isfinite(radius) or not 1 <= radius <= 1000:
        raise ValueError("Invalid ROI radius")
    lat_delta = radius / 110.574
    lon_delta = min(180, radius / (111.320 * max(.01, math.cos(math.radians(lat)))))
    clauses = ["t.bucket >= ?", "t.lat BETWEEN ? AND ?"]
    values = [int(since), round(max(-90, lat - lat_delta) * 100), round(min(90, lat + lat_delta) * 100)]
    if lon_delta < 180:
        west, east = ((lon - lon_delta + 180) % 360 - 180, (lon + lon_delta + 180) % 360 - 180)
        if west <= east:
            clauses.append("t.lon BETWEEN ? AND ?")
            values.extend((round(west * 100), round(east * 100)))
        else:
            clauses.append("(t.lon >= ? OR t.lon <= ?)")
            values.extend((round(west * 100), round(east * 100)))
    rows = db.execute(f"""
        SELECT t.hex, t.bucket, t.lat, t.lon, t.callsign, t.track, t.altitude, t.rate, a.registration
        FROM traffic t JOIN aircraft a USING(hex)
        WHERE {' AND '.join(clauses)}
        ORDER BY t.bucket DESC
    """, values)
    flights = {}
    for row in rows:
        plane_lat, plane_lon = row["lat"] / 100, row["lon"] / 100
        if distance_km(lat, lon, plane_lat, plane_lon) > radius:
            continue
        # Keep the callsign and flight conditions observed inside the ROI.
        # Legacy cells lack this evidence, so never infer it from a later visit.
        key = (row["hex"], row["callsign"] or "")
        if key not in flights:
            flights[key] = {"hex": row["hex"], "last": row["bucket"], "registration": clean_registration(row["registration"], row["hex"]),
                            "callsign": key[1], "lat": plane_lat, "lon": plane_lon,
                            "track": row["track"], "alt_baro": row["altitude"], "baro_rate": row["rate"]}
    start = max(0, int(offset))
    return list(flights.values())[start:start + 100]


def receiver_range(db, since, lat, lon):
    """Return the furthest aircraft position received by this Pi since the given time."""
    rows = db.execute("SELECT DISTINCT lat, lon FROM traffic WHERE bucket >= ?", (int(since),))
    return max((distance_km(float(lat), float(lon), row["lat"] / 100, row["lon"] / 100)
                for row in rows), default=0)


def clean_registration(value, addr=""):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value).strip()
    value = "".join("-" if unicodedata.category(c) == "Pd" else c
                    for c in value if unicodedata.category(c) != "Cf")
    if not value.isascii():
        return ""
    value = value.upper()
    if value in {"UNKNOWN", "NONE", "NULL", "UNREG", "N-A", "NA", "ZZZZ", addr.upper().lstrip("~")}:
        return ""
    return value if re.fullmatch(r"(?=.{2,20}$)[A-Z0-9]+(?:[.-][A-Z0-9]+)*", value) else ""


def enrich(plane, record, airline=None):
    for key, fallback in (("registration", "r"), ("model", "t"), ("description", "desc"), ("operator", "ownOp")):
        plane[key] = (record[key] if record else None) or plane.get(fallback) or ""
    addr = plane.get("hex", "")
    plane["registration"] = clean_registration(plane["registration"], addr) or clean_registration(plane.get("r"), addr)
    callsign = (plane.get("flight") or "").strip().upper()
    plane["flight"] = callsign if CALLSIGN.fullmatch(callsign) else ""
    if airline:
        plane["operator"] = airline["name"]
    text = f"{plane['operator']} {plane['description']}".lower()
    flags = record["flags"] if record else ""
    alerts = []
    if flags.startswith("1") or int(plane.get("dbFlags", 0)) & 1:
        alerts.append("Military")
    if re.search(r"\b(government|royal flight|presidential|head of state|vip)\b", text):
        alerts.append("Government / VIP")
    if (re.search(r"\b(cargo|freight|freighter|fedex|dhl|ups airlines)\b", text)
            or plane.get("flight", "").startswith(("FDX", "UPS", "GTI", "CLX", "BCS"))):
        alerts.append("Cargo")
    if plane["model"] in {"A337", "BLCF", "A124", "C5M", "B52", "B2", "EUFI"}:
        alerts.append("Unusual type")
    plane["categories"] = alerts


def record_feed(db, planes, stamp):
    for plane in planes:
        addr = plane["hex"]
        callsign = plane.get("flight", "").strip()
        db.execute("""
            INSERT INTO aircraft VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(hex) DO UPDATE SET last=excluded.last,
              registration=coalesce(nullif(excluded.registration, ''), aircraft.registration),
              model=coalesce(nullif(excluded.model, ''), aircraft.model),
              operator=coalesce(nullif(excluded.operator, ''), aircraft.operator)
            """, (addr, stamp, stamp, plane["registration"], plane["model"], plane["operator"]))
        previous = db.execute("SELECT id, last FROM sightings WHERE hex=? ORDER BY id DESC LIMIT 1", (addr,)).fetchone()
        if previous and stamp - previous["last"] <= 1800:
            db.execute("UPDATE sightings SET last=?, callsign=coalesce(nullif(?, ''), callsign) WHERE id=?",
                       (stamp, callsign, previous["id"]))
        else:
            db.execute("INSERT INTO sightings(hex, first, last, callsign) VALUES (?, ?, ?, ?)", (addr, stamp, stamp, callsign))
        if position(plane):
            db.execute("""
                INSERT INTO traffic(bucket,hex,lat,lon,callsign,track,altitude,rate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket,hex,lat,lon) DO UPDATE SET
                    callsign=coalesce(nullif(excluded.callsign, ''), traffic.callsign),
                    track=excluded.track, altitude=excluded.altitude, rate=excluded.rate
                WHERE traffic.callsign IS NULL OR (excluded.callsign != '' AND excluded.callsign != traffic.callsign)
            """, (stamp // 300 * 300, addr, round(plane["lat"] * 100), round(plane["lon"] * 100),
                  callsign, plane.get("track"), plane.get("alt_baro"), plane.get("baro_rate")))


def collect():
    global SNAPSHOT
    saved = pruned = 0
    while True:
        try:
            feed = json.loads(FEED.read_text())
            now = int(time.time())
            if abs(now - feed["now"]) > 30:
                time.sleep(3)
                continue
            planes = [p for p in feed["aircraft"] if HEX.fullmatch(p.get("hex", "")) and p.get("seen", 999) <= 45]
            registry = STATE / "registry.sqlite"
            with closing(connect("registry.sqlite")) if registry.is_file() else nullcontext() as lookup:
                has_airlines = lookup and lookup.execute("SELECT 1 FROM sqlite_master WHERE name='airlines'").fetchone()
                for p in planes:
                    record = lookup.execute("SELECT * FROM registry WHERE hex=?", (p["hex"],)).fetchone() if lookup else None
                    operator_code = (p.get("flight") or "").strip().upper()[:3]
                    airline = lookup.execute("SELECT name FROM airlines WHERE code=?", (operator_code,)).fetchone() if has_airlines else None
                    enrich(p, record, airline)
            SNAPSHOT = {**feed, "aircraft": planes}
            if now - saved >= 20 and (planes or now - pruned >= 3600):
                with closing(connect()) as db, db:
                    record_feed(db, planes, now)
                    if now - pruned >= 3600:
                        db.execute("DELETE FROM traffic WHERE bucket < ?", (now - WEEK,))
                        pruned = now
                saved = now
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            if FEED.exists():
                print(f"Receiver: {error}", flush=True)
        time.sleep(3)


def stats(db, since):
    def counts(where):
        return dict(db.execute(f"""
            SELECT count(*) AS aircraft, count(DISTINCT nullif(registration, '')) AS registrations,
                   count(DISTINCT nullif(model, '')) AS types, count(DISTINCT nullif(operator, '')) AS operators
            FROM aircraft {where}
            """, (since,) if where else ()).fetchone())
    return {"today": counts("WHERE last >= ?"), "lifetime": counts(""),
            "newToday": db.execute("SELECT count(*) FROM aircraft WHERE first >= ?", (since,)).fetchone()[0]}


@lru_cache(maxsize=512)
def external(url, interval):
    # The time interval makes cache entries naturally expire without a background job.
    try:
        with urlopen(Request(url, headers={"User-Agent": "FlightTrackerKiosk/1.0"}), timeout=6) as response:
            body = response.read(1_000_000).decode()
            return json.loads(body) if body and "json" in response.headers.get("Content-Type", "") else body
    except (OSError, ValueError):
        return None


def provider(url, seconds):
    return external(url, int(time.time() // seconds))


def receiver_location():
    # Use a position already published by the local decoder when available.
    try:
        data = json.loads(FEED.with_name("receiver.json").read_text(encoding="utf-8"))
        lat, lon = float(data["lat"]), float(data["lon"])
        if abs(lat) <= 90 and abs(lon) <= 180 and (lat or lon):
            return {"lat": lat, "lon": lon, "name": "Receiver", "source": "receiver"}
    except (KeyError, TypeError, ValueError, OSError):
        pass
    return detected_location()


def detected_location():
    # Try separate services so one outage or network block cannot prevent the map locating itself.
    for url in ("https://ipwho.is/", "https://ipapi.co/json/"):
        data = provider(url, 21600)
        if not isinstance(data, dict) or data.get("success") is False:
            continue
        lat, lon = data.get("latitude"), data.get("longitude")
        if (not isinstance(lat, (int, float)) or not isinstance(lon, (int, float))
                or not math.isfinite(lat) or not math.isfinite(lon)
                or abs(lat) > 90 or abs(lon) > 180):
            continue
        timezone = data.get("timezone")
        if isinstance(timezone, dict):
            timezone = timezone.get("id")
        region = data.get("region") or data.get("region_name") or data.get("regionName")
        country = data.get("country") or data.get("country_name")
        name = ", ".join(part for part in (data.get("city"), region, country) if part)
        return {"lat": lat, "lon": lon, "name": name or "Detected location", "timezone": timezone or "UTC"}
    return None


def coordinates(args):
    lat, lon = float(args["lat"]), float(args["lon"])
    if not math.isfinite(lat) or not math.isfinite(lon) or abs(lat) > 90 or abs(lon) > 180:
        raise ValueError("Invalid coordinates")
    return lat, lon


def flight_route(callsign):
    # Callsign routes are periodically reused; short cache lifetime limits stale matches.
    data = provider(f"https://api.adsbdb.com/v0/callsign/{callsign}", 180)
    response = data.get("response") if isinstance(data, dict) else None
    route = response.get("flightroute") if isinstance(response, dict) else None
    if not isinstance(route, dict):
        return None
    # readsb supplies the operational callsign, including any letter suffix.
    if (route.get("callsign_icao") or route.get("callsign")) != callsign:
        return None
    return route


def standing_route(callsign):
    """Return only a single unambiguous leg for the exact operational callsign."""
    if not CALLSIGN.fullmatch(callsign):
        return None
    url = f"https://vrs-standing-data.adsb.lol/routes/{callsign[:2]}/{callsign}.json"
    data = provider(url, 900)
    if not isinstance(data, dict) or data.get("callsign") != callsign:
        return None
    stops = data.get("_airports")
    if not isinstance(stops, list) or len(stops) != 2:
        return None
    route = {"callsign_icao": callsign}
    for side, airport in zip(("origin", "destination"), stops):
        if not isinstance(airport, dict) or not AIRPORT.fullmatch(str(airport.get("icao") or "")):
            return None
        iata = airport.get("iata")
        route[side] = {"icao_code": airport["icao"],
                       "iata_code": iata if isinstance(iata, str) and re.fullmatch("[A-Z]{3}", iata) else None,
                       "latitude": airport.get("lat"), "longitude": airport.get("lon"),
                       "municipality": airport.get("location"), "name": airport.get("name")}
    if data.get("airport_codes") != f"{stops[0]['icao']}-{stops[1]['icao']}":
        return None
    return route


def aircraft_portrait(*text):
    return bool(re.search(r"\b(?:side[- ](?:on|views?|profiles?)|front[- ](?:on|views?)|head[- ]on|profile views?)\b",
                          " ".join(html.unescape(re.sub(r"<[^>]*>", "", item or "")) for item in text), re.I))


def aircraft_airborne(*text):
    return bool(re.search(r"\b(?:in[- ]flight|airborne|air[- ]to[- ]air|flying|en route|final approach|approaching|taking off|take[- ]?off|landing|climbing|departing)\b",
                          " ".join(html.unescape(re.sub(r"<[^>]*>", "", item or "")) for item in text), re.I))


def aircraft_interior(*text):
    return bool(re.search(r"\b(?:cockpits?|cabins?|interiors?|aisles?|seats?|seatbacks?|lavatories|inside the (?:plane|aircraft)|from inside the aircraft|view from (?:the )?(?:cabin|window)|seating|economy class|business class|first class|in[- ]flight entertainment|overhead bin|cabin crew|aircraft lavatory|airplane bathroom|wing(?:tip|let)?|sharklet|wing and winglet|jet engine|landing gear|gear actuation|wheel well|aircraft antenna|engines?|turbofan|close[- ]?up|PW[0-9]{4}[A-Z]*|CFM56)\b",
                          " ".join(html.unescape(re.sub(r"<[^>]*>", "", item or "")) for item in text), re.I))


def aircraft_irrelevant_photo(*text):
    return bool(re.search(r"\b(?:food|meal|catering|galley|menu|cuisine|restaurant|snack|beverage|breakfast|lunch|dinner|serving tray|meal tray|in[- ]flight service)\b",
                          " ".join(html.unescape(re.sub(r"<[^>]*>", "", item or "")) for item in text), re.I))


def lookup_registration(addr):
    if not re.fullmatch("[0-9a-f]{6}", addr):
        return ""
    data = provider(f"https://api.adsbdb.com/v0/aircraft/{addr.upper()}", 86400)
    response = data.get("response") if isinstance(data, dict) else None
    aircraft = response.get("aircraft") if isinstance(response, dict) else None
    if isinstance(aircraft, dict) and aircraft.get("mode_s") == addr.upper():
        registration = clean_registration(aircraft.get("registration"), addr)
        if registration and (STATE / "sightings.sqlite").is_file():
            with closing(connect()) as db, db:
                db.execute("UPDATE aircraft SET registration=? WHERE hex=? AND registration=''", (registration, addr))
        return registration
    return ""


def alternate_photo(addr, registration):
    # Airport-Data may ignore the registration parameter. Check the photo's
    # own metadata before accepting an address which could have been reassigned.
    if not re.fullmatch("[0-9a-f]{6}", addr) or not clean_registration(registration, addr):
        return None
    data = provider(f"https://airport-data.com/api/ac_thumb.json?m={addr.upper()}&r={registration}&n=3", 3600)
    photos = data.get("data") if isinstance(data, dict) else None
    if not isinstance(photos, list):
        return None
    for photo in photos[:3]:
        if not isinstance(photo, dict):
            continue
        link, image = photo.get("link", ""), photo.get("image", "")
        if not (re.fullmatch(r"https://airport-data\.com/aircraft/photo/\d+", link)
                and image.startswith("https://airport-data.com/images/aircraft/thumbnails/")
                and photo.get("photographer")):
            continue
        page = provider(link, 3600)
        if not isinstance(page, str):
            continue
        for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
            try:
                meta = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(meta, dict) or meta.get("@type") != "ImageObject":
                continue
            title = meta.get("name", "")
            scene = f"{title} {meta.get('description', '')}"
            if (re.match(rf"Aircraft {re.escape(registration)}(?: |$)", title, re.I)
                    and meta.get("thumbnailUrl") == image
                    and not aircraft_interior(scene) and not aircraft_irrelevant_photo(scene)):
                return {"link": link, "thumbnail": image, "caption": title, "photographer": photo["photographer"]}
    return None


def photo_lookup(addr, registration, portrait=False):
    with closing(connect()) as db:
        saved = db.execute("SELECT photo FROM photos WHERE hex=? AND registration=?", (addr, registration)).fetchone()
    fallback = None
    if saved:
        cached = json.loads(saved["photo"])
        if not aircraft_interior(cached.get("caption")) and not aircraft_irrelevant_photo(cached.get("caption")):
            return cached
    route = f"reg/{registration}" if registration else f"hex/{addr}"
    data = provider(f"https://api.planespotters.net/pub/photos/{route}", 3600)
    photos = data.get("photos", []) if isinstance(data, dict) else []
    reference = None
    for photo in photos or []:
        if not isinstance(photo, dict):
            continue
        thumbnail = (photo.get("thumbnail_large") or photo.get("thumbnail") or {}).get("src", "")
        link = photo.get("link", "")
        caption = " ".join(filter(None, (photo.get("caption"), photo.get("description"))))
        if registration and photo.get("registration") and clean_registration(photo["registration"]) != registration:
            continue
        if aircraft_interior(caption) or aircraft_irrelevant_photo(caption):
            continue
        if (urlsplit(thumbnail).scheme == "https" and urlsplit(thumbnail).hostname in
                {"cdn.planespotters.net", "t.plnspttrs.net", "cdn.plnspttrs.net"}
                and urlsplit(link).scheme == "https" and urlsplit(link).hostname in {"www.planespotters.net", "planespotters.net"}
                and photo.get("photographer")):
            reference = {"thumbnail": thumbnail, "link": link, "photographer": photo["photographer"],
                         "caption": caption}
            if portrait and not aircraft_portrait(caption):
                # The provider normally omits angle/caption metadata. Keep a
                # valid photo of the exact aircraft instead of rejecting it.
                fallback = fallback or reference
                reference = None
                continue
            break
    reference = reference or fallback
    if not reference and registration:
        reference = commons_photo(registration, portrait)
    if reference:
        with closing(connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO photos VALUES (?, ?, ?)", (addr, registration, json.dumps(reference)))
    return reference


def commons_photo(registration, portrait=False, model_name="", family="", operator=""):
    family_terms = {"light": "light aircraft in flight", "business": "business jet in flight",
                    "regional": "regional airliner in flight", "narrowbody": "narrow body airliner in flight",
                    "widebody": "wide body airliner in flight", "turboprop": "turboprop aircraft in flight",
                    "fighter": "fighter aircraft in flight", "helicopter": "helicopter in flight",
                    "glider": "glider in flight", "oversize": "large cargo aircraft in flight",
                    "bomber": "bomber aircraft in flight", "generic": "aircraft in flight",
                    "airship": "airship in flight", "balloon": "hot air balloon in flight",
                    "drone": "unmanned aerial vehicle in flight", "satellite": "satellite",
                    "ground": "airport ground vehicle", "parachute": "parachute in flight",
                    "ultralight": "ultralight aircraft in flight"}
    if family and not model_name:
        if family not in family_terms:
            return None
        model_name = family_terms[family]
    # Commons' generator treats OR combined with intitle as a literal query on
    # some endpoints. Search the aircraft name directly; the registration is
    # handled separately by photo_lookup when an exact airframe is available.
    term = model_name.upper() if model_name else registration
    pattern = r"[\s_.-]*".join(map(re.escape, re.split(r"[\s_.-]+", term)))
    identity_pattern = re.compile(rf"(?<![A-Z0-9]){pattern}(?![A-Z0-9])")
    search = f'intitle:"{term}"'
    query = urlencode({"action": "query", "generator": "search", "gsrsearch": search,
                       "gsrnamespace": 6, "gsrlimit": 24 if model_name else 12, "prop": "imageinfo",
                       "iiextmetadatafilter": "Categories|Artist|ImageDescription|LicenseShortName",
                       "iiprop": "url|mime|size|extmetadata", "iiurlwidth": 900, "format": "json"})
    data = provider(f"https://commons.wikimedia.org/w/api.php?{query}", 3600)
    pages = data.get("query", {}).get("pages", {}) if isinstance(data, dict) else {}
    candidates = []
    for page in sorted(pages.values(), key=lambda item: item.get("index", 0)):
        title = page.get("title", "")
        for image in page.get("imageinfo", []):
            metadata = image.get("extmetadata", {})
            description = metadata.get("ImageDescription", {}).get("value", "")
            categories = metadata.get("Categories", {}).get("value", "")
            identity = " ".join((title, description, categories)).upper() if model_name else title.upper()
            if not identity_pattern.search(identity):
                continue
            if (image.get("mime") != "image/jpeg" or
                    re.search(r"\b(silhouette|(?:line )?drawing|illustration|rendering|concept art|scale model|toy aircraft|advertisement|advertising|poster|postcard|painting|engraving|lithograph)\b",
                              f"{title} {description} {categories}", re.I)):
                continue
            scene = f"{title} {description} {categories}".replace("_", " ")
            if aircraft_interior(scene) or aircraft_irrelevant_photo(scene):
                continue
            if model_name:
                if re.search(r"\b(parked|taxiing|apron|terminal|hangar|at gate|static display|museum|stored)\b", scene, re.I):
                    continue
                if re.search(r"\b(airport|aerodrome)\b", scene, re.I) and not aircraft_airborne(scene):
                    continue
            preferred = (portrait or bool(model_name)) and aircraft_portrait(scene)
            width, height = image.get("width", 0), image.get("height", 0)
            if not isinstance(width, (int, float)) or width < 480:
                continue
            license_name = metadata.get("LicenseShortName", {}).get("value", "")
            artist = html.unescape(re.sub(r"<[^>]*>", "", metadata.get("Artist", {}).get("value", ""))).strip()
            thumbnail, link = image.get("thumburl", ""), image.get("descriptionurl", "")
            if (artist and license_name.startswith(("CC BY", "CC0", "Public domain"))
                    and urlsplit(thumbnail).scheme == "https"
                    and urlsplit(thumbnail).hostname in {"upload.wikimedia.org", "thumb.wikimedia.org"}
                    and urlsplit(link).scheme == "https" and urlsplit(link).hostname == "commons.wikimedia.org"):
                reference = {"thumbnail": thumbnail, "link": link, "photographer": artist[:140], "license": license_name,
                             "caption": title.removeprefix("File:").rsplit(".", 1)[0]}
                same_operator = bool(operator and operator.casefold() in scene.casefold())
                candidates.append(((same_operator, preferred, aircraft_airborne(scene), width * height), reference))
    if not candidates:
        return None
    ranked = [photo for _, photo in sorted(candidates, key=lambda item: item[0], reverse=True)]
    if len(ranked) > 1:
        ranked[0]["alternatives"] = ranked[1:3]
    return ranked[0]


# Manually checked side or front views, keyed by aircraft designator.
TYPE_PHOTOS = {
    "EUFI": ("ae", "German_Air_Force_%2830%2B58%29_Eurofighter_Typhoon.jpg", "Gerard van der Schaaf", "CC BY 2.0"),
    "AT76": ("57", "ATR_72-600_in_flight.jpg", "ATR Aircraft", "CC BY-SA 2.0"),
    "EC45": ("ab", "Avera_Careflight_H145.jpg", "Ceptyler", "CC BY-SA 4.0"),
    "A321": ("d3", "BMI_Airbus_A321.jpg", "David Ingham from Bury, Lancashire, England", "CC BY-SA 2.0"),
    "ASK21": ("69", "044_Glider_Schleicher_ASK_21_in_cloudy_conditions_in_Innsbruck%2C_Austria.jpg", "Marek Ślusarczyk (Tupungato)", "CC BY 3.0"),
    "A337": ("b9", "Airbus_A330-743L_Beluga_XL.jpg", "Samson Ng . D201@EAL", "CC BY-SA 4.0"),

    "B2": ("f0", "Northrop_Grumman_B-2A_Spirit%2C_USA_-_Air_Force_AN2217961.jpg", "Oleg V. Belyakov - AirTeamImages", "CC BY-SA 3.0"),
    "B52": ("f9", "A_Boeing_B-52H_Stratofortress_in_flight_over_the_Persian_Gulf_%28190521-F-XN348-9173%29.jpg", "Senior Airman Keifer Bowes", "Public domain"),
    "H47": ("5b", "CH-47F_Chinook_PEO_AVN_DVIDS591778.jpg", "Mark Marcus", "Public domain"),
    "A320": ("90", "G-EUUA_Airbus_A320-232_%28cn_1661%29_British_Airways._%2811490402103%29.jpg", "Andrew Thomas", "CC BY-SA 2.0"),
    "B789": ("47", "Thai_Boeing_787_HS-TWA_Perth_2025_%2806%29.jpg", "Bahnfrend", "CC BY-SA 4.0"),
}


MODEL_NAMES = {
    "A3ST": "Airbus A300-600ST", "A319": "Airbus A319", "A320": "Airbus A320", "A321": "Airbus A321",
    "A20N": "Airbus A320neo", "A21N": "Airbus A321neo", "A388": "Airbus A380",
    "A359": "Airbus A350-900", "A333": "Airbus A330-300", "B738": "Boeing 737-800",
    "B38M": "Boeing 737 MAX 8", "B789": "Boeing 787-9", "B77W": "Boeing 777-300ER",
    "E190": "Embraer 190", "E170": "Embraer 170", "AT76": "ATR 72-600", "C172": "Cessna 172",
}


def type_photo(code, model_name, family="", operator=""):
    key = "ASK21" if code == "GLID" and model_name.casefold() == "schleicher ask 21" else code
    if code and not re.fullmatch(r"[A-Z0-9]{2,6}", code):
        return None
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .()/-]{2,79}", model_name) or
            model_name.upper() in {"UNKNOWN", "N/A", "UNIDENTIFIED FLYING OBJECT"}):
        model_name = ""
    model_name = MODEL_NAMES.get(code, model_name)
    if not model_name and code not in {"", "ZZZZ"}:
        model_name = code
    if not model_name and not family:
        return None
    photo = commons_photo(code, model_name=model_name, family=family, operator=operator)
    if photo:
        return photo
    if key in TYPE_PHOTOS:
        shard, file, photographer, license_name = TYPE_PHOTOS[key]
        return {"thumbnail": f"https://thumb.wikimedia.org/wikipedia/commons/thumb/{shard[0]}/{shard}/{file}/960px-{file}",
                "link": f"https://commons.wikimedia.org/wiki/File:{file}",
                "photographer": photographer, "license": license_name, "caption": file}
    return None


def collect_photos():
    while True:
        try:
            now = int(time.time())
            with closing(connect()) as db, db:
                row = db.execute("""
                    SELECT a.hex, a.registration FROM aircraft a
                    LEFT JOIN photos p ON a.hex=p.hex AND a.registration=p.registration
                    LEFT JOIN photo_attempts t ON a.hex=t.hex AND a.registration=t.registration
                    WHERE p.hex IS NULL AND a.registration != '' AND (t.attempted IS NULL OR t.attempted < ?)
                    ORDER BY a.last DESC LIMIT 1
                """, (now - WEEK,)).fetchone()
                if row:
                    db.execute("INSERT OR REPLACE INTO photo_attempts VALUES (?, ?, ?)",
                               (row["hex"], row["registration"], now))
            if row and TAIL.fullmatch(row["registration"]):
                photo_lookup(row["hex"], row["registration"], portrait=True)
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"Photo lookup: {error}", flush=True)
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    def local_device_request(self):
        try:
            return (ipaddress.ip_address(self.client_address[0]).is_loopback and
                    urlsplit("http://" + self.headers.get("Host", "")).hostname in
                    {"localhost", "127.0.0.1", "::1"})
        except ValueError:
            return False

    def do_POST(self):
        actions = {"/flighttracker/api/device/browser": "browser",
                   "/flighttracker/api/device/shutdown": "shutdown",
                   "/flighttracker/api/device/exit": "exit",
                   "/flighttracker/api/wifi/connect": "wifi-connect"}
        if self.path not in actions:
            self.send_error(404)
            return
        if (not self.local_device_request() or
                self.headers.get("Origin") != "http://" + self.headers.get("Host", "")):
            self.send_error(403, "Device controls are only available on the unit")
            return
        try:
            if actions[self.path] in {"browser", "wifi-connect"}:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if actions[self.path] == "browser":
                    if not isinstance(body, dict) or not isinstance(body.get("url"), str):
                        raise ValueError("Invalid source link")
                    open_source_link(body["url"])
                else:
                    if not isinstance(body, dict):
                        raise ValueError("Invalid Wi-Fi credentials")
                    connect_wifi(body.get("ssid"), body.get("password", ""))
            else:
                device_action(actions[self.path])
            self.send(b'{"ok":true}', "application/json")
        except ValueError:
            self.send_error(400, "Invalid request")
        except (OSError, subprocess.SubprocessError) as error:
            if self.path != "/flighttracker/api/wifi/connect":
                print(f"Device control: {error}", flush=True)
            self.send_error(503, "Could not open device controls")

    def do_GET(self):
        path = urlsplit(self.path)
        args = {key: values[-1] for key, values in parse_qs(path.query).items()}
        try:
            if path.path.startswith("/flighttracker/api/"):
                data = self.api(path.path.rsplit("/", 1)[-1], args)
                self.send(json.dumps(data, allow_nan=False).encode(), "application/json")
                return
            files = {
                "/flighttracker/": APP / "index.html",
                "/flighttracker/wifi": APP / "wifi-setup.html",
                **{f"/flighttracker/{n}": APP / n for n in ("tracker.js", "aircraft.js", "solar.js", "tracker.css", "ufo-easter-egg.jpeg")},
                **{f"/javascript/leaflet/{n}": LEAFLET / n for n in ("leaflet.js", "leaflet.css")},
            }
            if path.path == "/":
                self.send_response(302)
                self.send_header("Location", "/flighttracker/")
                self.end_headers()
                return
            file = files.get(path.path)
            if file is None:
                self.send_error(404)
                return
            content_type = "text/javascript" if file.suffix == ".js" else mimetypes.guess_type(file.name)[0]
            self.send(file.read_bytes(), content_type or "application/octet-stream")
        except (KeyError, ValueError, OverflowError):
            self.send_error(400, "Invalid request")
        except (BrokenPipeError, ConnectionResetError):
            return

    def send(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def api(self, action, args):
        if action in {"wifi-status", "wifi-networks"}:
            if not self.local_device_request():
                raise KeyError(action)
            if action == "wifi-status":
                return {"connected": wifi_connected()}
            try:
                return {"networks": wifi_networks()}
            except (OSError, subprocess.SubprocessError):
                return {"networks": [], "error": True}
        if action == "device":
            return {"available": self.local_device_request() and device_controls_available()}
        if action == "location":
            return receiver_location()
        if action == "receiver-range":
            location = args if "lat" in args else receiver_location()
            if not location:
                return {"maxKm": 0}
            lat, lon = coordinates(location)
            with closing(connect()) as db:
                return {"maxKm": receiver_range(db, time.time() - WEEK, lat, lon)}
        if action == "type-photo":
            return type_photo(args.get("type", ""), args.get("name", ""), args.get("family", ""),
                              args.get("operator", "")[:80])
        if action == "registration":
            return lookup_registration(args["hex"])
        if action == "alternate-photo":
            return alternate_photo(args["hex"], clean_registration(args.get("registration")))
        if action == "live":
            return SNAPSHOT
        if action == "route":
            callsign = args.get("callsign", "").strip().upper()
            if not CALLSIGN.fullmatch(callsign):
                return None
            return standing_route(callsign) if args.get("source") == "vrs" else flight_route(callsign)
        if action == "photo":
            addr, reg = args["hex"], args.get("registration", "")
            portrait = args.get("view") == "portrait"
            if not HEX.fullmatch(addr) or (portrait and not TAIL.fullmatch(reg)):
                return None
            return photo_lookup(addr, reg if TAIL.fullmatch(reg) else "", portrait)
        if action == "radar":
            data = provider("https://api.rainviewer.com/public/weather-maps.json", 300)
            for frame in reversed(data.get("radar", {}).get("past", []) if isinstance(data, dict) else []):
                if isinstance(frame.get("time"), int) and re.fullmatch(r"/v2/radar/[A-Za-z0-9_-]+", frame.get("path", "")):
                    return {"time": frame["time"], "path": frame["path"]}
            return None
        if action == "aviation":
            code = args["station"]
            if not AIRPORT.fullmatch(code):
                raise ValueError("Invalid airport code")
            return {kind: provider(f"https://aviationweather.gov/api/data/{kind}?ids={code}", 600) for kind in ("metar", "taf")}
        with closing(connect()) as db:
            if action == "stats":
                return stats(db, int(args["since"]))
            if action == "log":
                return flight_log(db, int(args.get("since", time.time() - 86400)), args["lat"], args["lon"],
                                  args.get("radius", 8.04672), args.get("offset", 0))
            if action == "heat":
                return [list(row) for row in db.execute("""
                    SELECT lat/100.0, lon/100.0, count(*) FROM traffic WHERE bucket >= ?
                    GROUP BY lat, lon ORDER BY count(*) DESC LIMIT 2500
                    """, (int(time.time()) - WEEK,))]
        raise KeyError(action)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["--import-aircraft"]:
        import_aircraft()
    else:
        init()
        threading.Thread(target=collect, daemon=True).start()
        threading.Thread(target=collect_photos, daemon=True).start()
        ThreadingHTTPServer(("0.0.0.0", int(os.getenv("FLIGHTTRACKER_PORT", 8765))), Handler).serve_forever()
