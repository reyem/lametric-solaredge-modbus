"""Read a SolarEdge inverter over Modbus TCP and serve LaMetric "My Data DIY" frames.

Read-only: the only Modbus function used is 3 (read holding registers).
"""
import base64
import json
import logging
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("solaredge")

BATTERY_BASES = (0xE100, 0xE200)
LABELS = {"solar": "Solar power", "today": "Solar energy today", "house": "House consumption",
          "grid": "Grid import / export", "battery": "Battery charge",
          "solar_today": "Solar power + today",
          "house_battery": "House + battery bar"}
FRAME_NAMES = tuple(LABELS)
DEFAULT_FRAMES = ("solar", "today", "house", "grid", "battery")
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
STALE_AFTER = 300  # seconds without a good reading before showing "offline"
MAX_GAP = 300      # longest pause between readings that still counts as energy


# --- Modbus -----------------------------------------------------------------

class ModbusError(Exception):
    """The inverter answered, but refused the request."""


class Modbus:
    def __init__(self, host, port, unit=1, timeout=5):
        self.unit = unit
        self.tid = 0
        self.sock = socket.create_connection((host, port), timeout)
        self.sock.settimeout(timeout)

    def close(self):
        self.sock.close()

    def _recv(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("connection closed by inverter")
            data += chunk
        return data

    def read(self, address, count):
        self.tid = (self.tid + 1) % 0x10000
        self.sock.sendall(
            struct.pack(">HHHBBHH", self.tid, 0, 6, self.unit, 3, address, count))
        tid, _, length = struct.unpack(">HHH", self._recv(6))
        body = self._recv(length)
        if tid != self.tid or len(body) < 3:
            raise ConnectionError("unexpected Modbus reply")
        if body[1] & 0x80:
            raise ModbusError(f"exception {body[2]} at register {address}")
        data = body[3:]
        if len(data) != count * 2:
            raise ConnectionError("short Modbus reply")
        return data


def scaled(data, value_reg, scale_reg):
    """SunSpec int16 with its scale factor; None if not implemented."""
    value, = struct.unpack_from(">h", data, value_reg * 2)
    scale, = struct.unpack_from(">h", data, scale_reg * 2)
    if value == -0x8000 or scale == -0x8000:
        return None
    return value * 10.0 ** scale


def float_le(data, reg):
    """SolarEdge float32: low word first. None if not a usable number."""
    raw = data[reg * 2:reg * 2 + 4]
    value, = struct.unpack(">f", raw[2:] + raw[:2])
    return value if math.isfinite(value) and abs(value) < 1e9 else None


# --- Inverter ---------------------------------------------------------------

class Inverter:
    def __init__(self, modbus, use_battery=True):
        self.modbus = modbus
        self.use_battery = use_battery
        self.batteries_seen = set()
        self.inverter = self.meter = None
        self._discover()

    def _discover(self):
        """Walk the SunSpec blocks to find the inverter and the grid meter."""
        if self.modbus.read(40000, 2) != b"SunS":
            raise ConnectionError("no SunSpec device found")
        address, option = 40002, ""
        for _ in range(40):
            model, length = struct.unpack(">HH", self.modbus.read(address, 2))
            if model == 0xFFFF or length == 0:
                break
            start = address + 2
            if model == 1:
                option = self.modbus.read(start + 32, 8).split(b"\0")[0].decode("ascii", "replace")
            elif model in (101, 102, 103) and self.inverter is None:
                self.inverter = start
            elif 201 <= model <= 204 and self.meter is None and option.strip() == "Export+Import":
                self.meter = start
            address = start + length
        if self.inverter is None:
            raise ConnectionError("no supported inverter block found")
        log.info("inverter found, grid meter: %s", "yes" if self.meter else "no")

    def _read_batteries(self):
        found = []
        for base in BATTERY_BASES if self.use_battery else ():
            try:
                rated = float_le(self.modbus.read(base + 0x42, 2), 0)
                live = self.modbus.read(base + 0x74, 18)
            except ModbusError:
                rated = live = None
            power = float_le(live, 0) if live else None
            soc = float_le(live, 16) if live else None
            if (rated or 0) > 0 and power is not None and soc is not None and 0 <= soc <= 100:
                self.batteries_seen.add(base)
                found.append((rated, power, soc))
            elif base in self.batteries_seen:
                # Without it, solar power would silently be wrong.
                raise ModbusError("battery stopped reporting")
        return found

    def read(self):
        data = self.modbus.read(self.inverter, 50)
        ac = scaled(data, 12, 13) or 0.0
        dc = scaled(data, 29, 30) or 0.0
        batteries = self._read_batteries()

        if batteries:
            # Inverter power includes the battery (positive = charging).
            battery_power = sum(b[1] for b in batteries)
            solar = max(0.0, dc + battery_power)
            capacity = sum(b[0] for b in batteries)
            soc = sum(b[0] * b[2] for b in batteries) / capacity
        else:
            solar, soc, battery_power = max(0.0, ac), None, None

        grid = house = None
        if self.meter:
            export = scaled(self.modbus.read(self.meter, 21), 16, 20)
            if export is None:
                raise ModbusError("meter has no valid reading")
            grid = -export + 0.0  # positive = importing
            house = max(0.0, ac + grid)
        return {"solar": solar, "house": house, "grid": grid, "battery": soc,
                "battery_power": battery_power}


# --- Saved data --------------------------------------------------------------

def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("ignoring unreadable file: %s", e)
        return None


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


class FrameChoice:
    """Which frames to show, in order. A saved choice wins over the default."""

    def __init__(self, path, default=DEFAULT_FRAMES):
        self.path = path
        self.lock = threading.Lock()
        self.names = self.check(default)
        saved = load_json(path)
        if saved is not None:
            try:
                self.names = self.check(saved)
            except ValueError as e:
                log.warning("ignoring saved frames: %s", e)

    @staticmethod
    def check(names):
        if not isinstance(names, (list, tuple)) or not names:
            raise ValueError("choose at least one frame")
        for name in names:
            if name not in FRAME_NAMES:
                raise ValueError(f"unknown frame: {name}")
        if len(set(names)) != len(names):
            raise ValueError("each frame can be used only once")
        return tuple(names)

    def save(self, names):
        names = self.check(names)
        with self.lock:
            save_json(self.path, names)
            self.names = names


# --- Energy today -----------------------------------------------------------

class DailyEnergy:
    """Adds up solar power over the day and keeps the total on disk."""

    def __init__(self, path):
        self.path = path
        self.day, self.wh = None, 0.0
        self.last = None  # (monotonic seconds, watts)
        self.saved_at = -math.inf
        state = load_json(path)
        if state is not None:
            try:
                self.day, self.wh = str(state["day"]), float(state["wh"])
            except (ValueError, KeyError, TypeError) as e:
                log.warning("ignoring unreadable state file: %s", e)

    def add(self, watts, now, day):
        if day != self.day:
            self.day, self.wh, self.last = day, 0.0, None
        if self.last and 0 < now - self.last[0] <= MAX_GAP:
            self.wh += (watts + self.last[1]) / 2 * (now - self.last[0]) / 3600
        self.last = (now, watts)
        if now - self.saved_at >= 60:
            self.saved_at = now
            self.save()
        return self.wh

    def save(self):
        if self.day is None:
            return
        try:
            save_json(self.path, {"day": self.day, "wh": self.wh})
        except OSError as e:
            log.warning("cannot save today's energy: %s", e)


# --- LaMetric frames --------------------------------------------------------

COLORS = {".": (0, 0, 0), "Y": (255, 200, 0), "O": (255, 110, 0), "G": (0, 220, 70),
          "R": (255, 40, 30), "B": (60, 140, 255), "W": (230, 230, 230), "D": (50, 50, 50)}


def icon(rows):
    """Turn 8x8 pixel art into the PNG data URI LaMetric accepts."""
    raw = b"".join(b"\0" + bytes(c for px in row for c in COLORS[px]) for row in rows.split())

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


SUN = icon("Y..Y...Y .Y....Y. ..YYYY.. Y.YYYY.. ..YYYY.Y ..YYYY.. .Y....Y. Y...Y..Y")
CHART = icon("......Y. ......Y. ...O..Y. ...O..Y. .O.O..Y. .O.O..Y. .O.O..Y. WWWWWWWW")
HOUSE = icon("...BB... ..BBBB.. .BBBBBB. BBBBBBBB .WWWWWW. .WW..WW. .WW..WW. .WW..WW.")
IMPORT = icon("...RR... ...RR... ...RR... RRRRRRRR .RRRRRR. ..RRRR.. ...RR... WWWWWWWW")
EXPORT = icon("...GG... ..GGGG.. .GGGGGG. GGGGGGGG ...GG... ...GG... ...GG... WWWWWWWW")
OFFLINE = icon("R......R .R....R. ..R..R.. ...RR... ...RR... ..R..R.. .R....R. R......R")


def battery_icon(soc):
    color = "R" if soc < 20 else "O" if soc < 50 else "G"
    filled = max(1, min(6, round(soc / 100 * 6)))
    rows = ["..WWWW.."] + ["W" + (color if i >= 6 - filled else ".") * 6 + "W"
                           for i in range(6)] + ["WWWWWWWW"]
    return icon(" ".join(rows))


def house_battery_icon(soc, power):
    """House above a bar: length is the charge, color is what the battery does."""
    color = "G" if power > 50 else "O" if power < -50 else "W"
    lit = max(1, min(8, round(soc / 100 * 8)))
    return icon("...BB... ..BBBB.. .BBBBBB. .WWWWWW. .WW..WW. .WW..WW. ........ "
                + color * lit + "D" * (8 - lit))


def fmt(value, unit):
    """Short enough for the display: 850W, 1.2kW, 12kW."""
    value = abs(value)
    if value < 999.5:
        return f"{value:.0f}{unit}"
    return f"{value / 1000:.1f}k{unit}" if value < 9950 else f"{value / 1000:.0f}k{unit}"


def frame(name, values):
    """One LaMetric frame, or None if there is no meter or no battery."""
    if name == "solar_today":
        return {"text": f"{fmt(values['solar'], 'W')} {fmt(values['today'], 'Wh')}", "icon": SUN}
    if name == "house_battery":
        if values.get("house") is None or values.get("battery") is None:
            return None
        return {"text": fmt(values["house"], "W"),
                "icon": house_battery_icon(values["battery"], values["battery_power"])}
    value = values.get(name)
    if value is None:
        return None
    if name == "battery":
        return {"text": f"{value:.0f}%", "icon": battery_icon(value)}
    if name == "today":
        return {"text": fmt(value, "Wh"), "icon": CHART}
    if name == "grid":
        return {"text": fmt(value, "W"), "icon": IMPORT if value >= 0 else EXPORT}
    return {"text": fmt(value, "W"), "icon": SUN if name == "solar" else HOUSE}


def build_frames(values, names):
    if values is None:
        return {"frames": [{"text": "offline", "icon": OFFLINE}]}
    frames = [f for f in (frame(n, values) for n in names) if f]
    return {"frames": frames or [{"text": "no data", "icon": OFFLINE}]}


def describe_frames(values, names):
    """Everything the settings page needs: chosen frames first, then the rest."""
    result = []
    for name in (*names, *(n for n in FRAME_NAMES if n not in names)):
        if values is None:
            preview = {"text": "offline"}
        else:
            preview = frame(name, values) or {"text": "no device"}
        result.append({"name": name, "label": LABELS[name], "enabled": name in names, **preview})
    return result


# --- Service ----------------------------------------------------------------

class Latest:
    """Most recent reading, replaced as a whole so requests never see a mix."""

    def __init__(self):
        self._item = None

    def set(self, values):
        self._item = (time.monotonic(), values)

    def get(self):
        item = self._item
        return item[1] if item and time.monotonic() - item[0] < STALE_AFTER else None


def make_server(port, latest, choice):
    with open(PAGE, "rb") as f:
        page = f.read()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def reply(self, body, status=200, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path, values = self.path.split("?")[0], latest.get()
            if path == "/":
                self.reply(page, kind="text/html; charset=utf-8")
            elif path == "/lametric.json":
                self.reply(build_frames(values, choice.names))
            elif path == "/api/frames":
                self.reply(describe_frames(values, choice.names))
            elif path == "/status":
                self.reply({"online": values is not None, "values": values})
            elif path == "/healthz":
                self.reply({"online": values is not None}, 200 if values else 503)
            else:
                self.reply({"error": "not found"}, 404)

        def do_PUT(self):
            # Browsers do not let other websites send a PUT here without
            # permission, which this service never gives.
            if self.path != "/api/frames":
                return self.reply({"error": "not found"}, 404)
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= 1000:
                    raise ValueError("bad request size")
                choice.save(json.loads(self.rfile.read(length)))
            except ValueError as e:
                return self.reply({"error": str(e)}, 400)
            except OSError as e:
                log.warning("cannot save frames: %s", e)
                return self.reply({"error": "cannot write to the data folder"}, 500)
            log.info("frames changed: %s", ", ".join(choice.names))
            self.reply({"frames": choice.names})

        def log_message(self, *args):
            log.debug(*args)

    return ThreadingHTTPServer(("", port), Handler)


def poll_forever(connect, latest, energy, interval):
    inverter, delay = None, interval
    while True:
        started = time.monotonic()
        try:
            if inverter is None:
                inverter = connect()
            values = inverter.read()
            values["today"] = energy.add(
                values["solar"], time.monotonic(), time.strftime("%Y-%m-%d"))
            latest.set(values)
            delay = interval
        except ModbusError as e:
            log.warning("reading skipped: %s", e)
        except OSError as e:
            log.warning("inverter not reachable: %s", e)
            if inverter:
                inverter.modbus.close()
                inverter = None
            delay = min(max(delay * 2, 10), 60)
        time.sleep(max(0.0, delay - (time.monotonic() - started)))


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(message)s")
    env = os.environ.get
    host = env("INVERTER_HOST")
    if not host:
        sys.exit("INVERTER_HOST is required")
    port, unit = int(env("INVERTER_PORT", "1502")), int(env("INVERTER_UNIT", "1"))
    use_battery = env("BATTERY", "auto").lower() != "off"
    names = [n.strip() for n in env("FRAMES", ",".join(DEFAULT_FRAMES)).split(",") if n.strip()]
    state_file = env("STATE_FILE", "/data/state.json")
    try:
        choice = FrameChoice(os.path.join(os.path.dirname(state_file), "frames.json"), names)
    except ValueError as e:
        sys.exit(f"FRAMES: {e}")

    def connect():
        modbus = Modbus(host, port, unit)
        try:
            return Inverter(modbus, use_battery)
        except Exception:
            modbus.close()
            raise

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    energy, latest = DailyEnergy(state_file), Latest()
    server = make_server(int(env("HTTP_PORT", "8765")), latest, choice)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        poll_forever(connect, latest, energy, max(1.0, float(env("POLL_SECONDS", "10"))))
    except KeyboardInterrupt:
        pass
    finally:
        energy.save()


if __name__ == "__main__":
    main()
