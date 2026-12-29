import base64
import json
import os
import socketserver
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import app


def f32(v):
    raw = struct.pack(">f", v)
    return struct.unpack(">HH", raw[2:] + raw[:2])


class FakeInverter:
    """Tiny Modbus server backed by a register dict."""

    def __init__(self, ac=0, dc=0, export=None, option="Export+Import", batteries=()):
        r = self.regs = {}
        self.put(40000, struct.unpack(">HH", b"SunS"))
        self.common(40002, "")
        self.put(40069, [103, 50] + [0] * 50)
        self.put(40071 + 12, [ac & 0xFFFF, 0])
        self.put(40071 + 29, [dc & 0xFFFF, 0])
        end = 40121
        if export is not None:
            self.common(end, option)
            self.put(end + 67, [203, 105] + [0] * 105)
            # scale factor -1: registers hold tenths of a watt
            r[end + 69 + 16], r[end + 69 + 20] = (export * 10) & 0xFFFF, 0xFFFF
            end += 67 + 107
        self.put(end, [0xFFFF, 0])
        for base, (rated, power, soc) in zip(app.BATTERY_BASES, batteries):
            self.put(base + 0x42, f32(rated))
            self.put(base + 0x74, [0] * 18)
            self.put(base + 0x74, f32(power))
            self.put(base + 0x84, f32(soc))
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                while q := self.request.recv(12):
                    tid, _, _, unit, fn, addr, n = struct.unpack(">HHHBBHH", q)
                    assert fn == 3, "service must never write"
                    try:
                        d = struct.pack(f">{n}H", *(fake.regs[a] for a in range(addr, addr + n)))
                        body = bytes([unit, 3, n * 2]) + d
                    except KeyError:
                        body = bytes([unit, 0x83, 2])
                    self.request.sendall(struct.pack(">HHH", tid, 0, len(body)) + body)

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def put(self, addr, values):
        self.regs.update(enumerate(values, addr))

    def common(self, addr, option):
        self.put(addr, [1, 65] + [0] * 65)
        self.put(addr + 34, struct.unpack(">8H", option.encode().ljust(16, b"\0")))


class InverterTest(unittest.TestCase):
    def connect(self, use_battery=True, **kw):
        self.fake = FakeInverter(**kw)
        modbus = app.Modbus("127.0.0.1", self.fake.server.server_address[1])
        self.addCleanup(self.fake.server.server_close)
        self.addCleanup(self.fake.server.shutdown)
        self.addCleanup(modbus.close)
        return app.Inverter(modbus, use_battery)

    def test_solar_only(self):
        self.assertEqual(self.connect(ac=3000, dc=3050).read(),
                         {"solar": 3000, "house": None, "grid": None, "battery": None,
                          "battery_power": None})

    def test_night_import(self):
        v = self.connect(export=-1048, batteries=[(9800, 0, 10)]).read()
        self.assertEqual((v["solar"], v["house"], v["grid"], v["battery"]), (0, 1048, 1048, 10))

    def test_charging_while_exporting(self):
        v = self.connect(ac=3000, dc=3100, export=1000, batteries=[(9800, 2000, 50)]).read()
        self.assertEqual((v["solar"], v["house"], v["grid"]), (5100, 2000, -1000))

    def test_discharge_is_not_solar(self):
        v = self.connect(ac=1950, dc=2000, export=0, batteries=[(9800, -2000, 50)]).read()
        self.assertEqual((v["solar"], v["house"], v["battery_power"]), (0, 1950, -2000))

    def test_invalid_second_battery_ignored(self):
        bad = -3.4028234663852886e+38
        v = self.connect(batteries=[(9800, 0, 40), (bad, 0, bad)]).read()
        self.assertEqual(v["battery"], 40)

    def test_lost_battery_skips_reading(self):
        inv = self.connect(batteries=[(9800, 0, 40)])
        inv.read()
        self.fake.put(0xE142, f32(-3.4e38))
        with self.assertRaises(app.ModbusError):
            inv.read()

    def test_production_meter_is_not_grid(self):
        self.assertIsNone(self.connect(ac=10, export=5, option="Production").read()["grid"])


class EnergyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "state.json")

    def test_adds_up_ignores_gaps_and_resets(self):
        e = app.DailyEnergy(self.path)
        e.add(1000, 0, "a")
        self.assertAlmostEqual(e.add(1000, 36, "a"), 10)
        self.assertAlmostEqual(e.add(1000, 5000, "a"), 10)
        self.assertEqual(e.add(1000, 5010, "b"), 0)

    def test_survives_restart(self):
        e = app.DailyEnergy(self.path)
        e.add(1000, 0, "a")
        e.add(1000, 36, "a")
        e.save()
        self.assertAlmostEqual(app.DailyEnergy(self.path).add(0, 9, "a"), 10)

    def test_corrupt_state(self):
        with open(self.path, "w") as f:
            f.write("[]")
        self.assertEqual(app.DailyEnergy(self.path).add(0, 0, "a"), 0)


class OutputTest(unittest.TestCase):
    def test_format(self):
        for v, want in ((0, "0W"), (999.4, "999W"), (999.6, "1.0kW"), (-1234, "1.2kW"),
                        (9949, "9.9kW"), (9960, "10kW")):
            self.assertEqual(app.fmt(v, "W"), want)

    def test_icons_are_png(self):
        for uri in (app.SUN, app.CHART, app.HOUSE, app.IMPORT, app.EXPORT, app.OFFLINE,
                    app.battery_icon(0), app.battery_icon(100)):
            self.assertTrue(base64.b64decode(uri.split(",")[1]).startswith(b"\x89PNG"))



class HttpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "frames.json")
        self.latest, self.choice = app.Latest(), app.FrameChoice(self.path)
        server = app.make_server(0, self.latest, self.choice)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data, method="PUT" if data else "GET")
        try:
            with urllib.request.urlopen(request) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def texts(self):
        return [f["text"] for f in json.loads(self.call("/lametric.json")[1])["frames"]]

    def online(self, **changes):
        self.latest.set({"solar": 5100, "today": 12345, "house": 2000, "grid": -1000,
                         "battery": 50, "battery_power": 0, **changes})

    def test_frames_and_health(self):
        self.assertEqual(self.texts(), ["offline"])
        self.assertEqual(self.call("/healthz")[0], 503)
        self.online()
        self.assertEqual(self.call("/healthz")[0], 200)
        self.assertEqual(self.texts(), ["5.1kW", "12kWh", "2.0kW", "1.0kW", "50%"])

    def test_choice_applies_and_survives_restart(self):
        self.online()
        self.assertEqual(self.call("/api/frames", ["battery", "solar"])[0], 200)
        self.assertEqual(self.texts(), ["50%", "5.1kW"])
        self.assertEqual(app.FrameChoice(self.path).names, ("battery", "solar"))

    def test_bad_choices_change_nothing(self):
        for bad in ([], ["nope"], ["solar", "solar"], {"solar": 1}, [["solar"]], "solar", "x" * 2000):
            self.assertEqual(self.call("/api/frames", bad)[0], 400, bad)
        self.assertEqual(self.choice.names, app.DEFAULT_FRAMES)
        self.assertFalse(os.path.exists(self.path))

    def test_damaged_file_uses_default(self):
        for content in ("{", '["nope"]', "[]"):
            with open(self.path, "w") as f:
                f.write(content)
            self.assertEqual(app.FrameChoice(self.path, ["grid"]).names, ("grid",))

    def test_page_and_preview(self):
        self.online(battery=None)
        self.choice.save(["grid"])
        self.assertIn(b"LaMetric frames", self.call("/")[1])
        items = json.loads(self.call("/api/frames")[1])
        self.assertEqual([(i["name"], i["enabled"]) for i in items][:2],
                         [("grid", True), ("solar", False)])
        self.assertEqual({i["name"]: i["text"] for i in items}["battery"], "no device")

    def test_house_with_battery_bar(self):
        self.choice.save(["house_battery"])
        icons = set()
        for power in (2000, -2000, 0):
            self.online(battery_power=power)
            self.assertEqual(self.texts(), ["2.0kW"])
            icons.add(self.call("/lametric.json")[1])
        self.assertEqual(len(icons), 3)
        self.online(battery=None, battery_power=None)
        self.assertEqual(self.texts(), ["no data"])

    def test_combined_solar_frame(self):
        self.online()
        self.choice.save(["solar_today", "grid"])
        self.assertEqual(self.texts(), ["5.1kW 12kWh", "1.0kW"])


if __name__ == "__main__":
    unittest.main()
