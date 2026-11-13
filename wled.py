# Minimal WLED-compatible HTTP JSON API.
#
# Enough for the Home Assistant "WLED" integration (add it by IP address):
#   GET  /json  /json/info  /json/state  /json/effects  /json/palettes
#   GET  /presets.json
#   GET  /json/si  /json/fxdata  /json/cfg  /reset
#   POST /json/state  (and /json, /json/si)
#   GET  /            web UI (index.htm stored next to main.py)
#
# Effect numbering exposed to WLED:
#   0 = Solid (colour from "col"), 1 = Auto (random show), 2..N+1 = effect 1..N
#
# The server is non-blocking and is polled from the effects' sleep() calls
# (see main.py), so it needs no thread and no change to the effects.

import json
import socket

import time
try:
    ticks_ms = time.ticks_ms
    ticks_diff = time.ticks_diff
except AttributeError:  # CPython (tests)
    ticks_ms = lambda: int(time.monotonic() * 1000)
    ticks_diff = lambda a, b: a - b

FX_SOLID = 0
FX_AUTO = 1
FX_FIRST = 2

# Every effect (Auto included) is also exposed as a preset, ID = fx + 1, so
# HA's Preset select lists them by name and always shows what is running.
# There are no playlists (pl = -1).

VERSION = "0.14.4"  # the HA integration requires >= 0.14.0


def connect_wifi(ssid, password, timeout_s=20):
    """Connect to WiFi, return the WLAN object (or None on failure)."""
    import network
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    # The default power saving makes the radio sleep between beacons: requests
    # take hundreds of ms or time out, and the AP may drop the client.
    try:
        wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0x10))
    except Exception as e:
        print("WiFi: cannot disable power saving:", e)
    if not wlan.isconnected():
        wlan.connect(ssid, password)
        start = ticks_ms()
        while not wlan.isconnected() and ticks_ms() - start < timeout_s * 1000:
            time.sleep(0.25)
    if wlan.isconnected():
        print("WiFi:", wlan.ifconfig())
        return wlan
    print("WiFi: connection failed")
    return None


def effect_names(effects):
    """Names from effect_names.py; docstrings (absent in .mpy) as a fallback."""
    try:
        from effect_names import NAMES
        if len(NAMES) == len(effects):
            return list(NAMES)
    except ImportError:
        pass
    names = []
    for i, fn in enumerate(effects):
        doc = (getattr(fn, "__doc__", None) or "").strip().split("\n")[0]
        cut = doc.lower().find(" effect")
        if cut > 0:
            doc = doc[:cut]
        doc = doc.rstrip(".")
        names.append(doc or "Effect %d" % (i + 1))
    return names


class WledServer:
    def __init__(self, led_strip, effects, num_leds, wlan=None, name="Plasma FX",
                 port=80):
        self.strip = led_strip
        self.num_leds = num_leds
        self.wlan = wlan
        self.name = name
        self.names = ["Solid", "Auto"] + effect_names(effects)
        self.on = True
        self.fx = FX_AUTO
        self.color = [255, 160, 0]
        self.sx = 128
        self.ix = 128
        self.frz = False      # freeze: running effect holds its current frame
        self.changed = False  # on/fx/colour changed: running effect should stop
        self.playing = -1     # effect actually running (differs from fx in Auto)
        # Nightlight: over "dur" minutes go from the brightness it started at
        # to "tbri" (mode 0 = at the end, 1-3 = fade), then off when tbri = 0
        self.nl = {"on": False, "dur": 60, "mode": 1, "tbri": 0}
        self._nl_start = 0     # ticks_ms() when it was turned on
        self._nl_from = 0      # brightness (0-255) it started at
        self._boot = time.time()   # ticks_ms() wraps after ~12 days
        self._ssid = None
        self._password = None
        self._wifi_check = ticks_ms()
        self._wifi_lost = None     # ticks_ms() when the link was found down

        self.sock = socket.socket()
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except Exception:
            pass
        self.sock.bind(socket.getaddrinfo("0.0.0.0", port)[0][-1])
        self.sock.listen(4)
        self.sock.setblocking(False)

    # ---------------- state <-> JSON ----------------

    @property
    def rev(self):
        """Mirrored strip; kept by the LED strip itself (LedStrip.reverse)."""
        return bool(getattr(self.strip, "reverse", False))

    @rev.setter
    def rev(self, value):
        try:
            self.strip.reverse = value
        except AttributeError:
            pass

    @property
    def bri(self):
        return int(round(self.strip.brightness * 255))

    def _mac(self):
        try:
            return "".join("%02x" % b for b in self.wlan.config("mac"))
        except Exception:
            return "000000000000"

    def info(self):
        try:
            import gc
            heap = gc.mem_free()
        except Exception:
            heap = 0
        try:
            ip = self.wlan.ifconfig()[0]
            rssi = self.wlan.status("rssi")
        except Exception:
            ip, rssi = "0.0.0.0", 0
        return {
            "ver": VERSION, "vid": 2403010, "name": self.name,
            "udpport": 21324, "live": False, "liveseg": -1, "lm": "",
            "lip": "", "ws": -1, "fxcount": len(self.names), "palcount": 1,
            "cpalcount": 0, "maps": [{"id": 0}],
            "leds": {"count": self.num_leds, "pwr": 0, "fps": 0, "maxpwr": 0,
                     "maxseg": 1, "seglc": [1], "lc": 1, "rgbw": False,
                     "wv": 0, "cct": 0},
            "str": False, "brand": "WLED", "product": "FOSS",
            "arch": "rp2350", "core": "micropython",
            "freeheap": heap, "uptime": int(time.time() - self._boot),
            "opt": 0, "mac": self._mac(), "ip": ip,
            "wifi": {"bssid": "", "rssi": rssi, "signal": 0, "channel": 0},
            "fs": {"u": 0, "t": 0, "pmt": 0}, "time": "",
        }

    def state(self):
        return {
            "on": self.on, "bri": max(1, self.bri), "transition": 0,
            "ps": self.fx + 1, "pl": -1,
            "nl": dict(self.nl, rem=self._nl_remaining()),
            "udpn": {"send": False, "recv": False, "sgrp": 0, "rgrp": 0},
            "lor": 0, "mainseg": 0,
            "playing": self.playing,  # non-standard: used by the web UI
            "seg": [{
                "id": 0, "start": 0, "stop": self.num_leds, "len": self.num_leds,
                "grp": 1, "spc": 0, "of": 0, "on": self.on, "frz": self.frz,
                "bri": 255, "cct": 127,
                "col": [list(self.color), [0, 0, 0], [0, 0, 0]],
                "fx": self.fx, "sx": self.sx, "ix": self.ix, "pal": 0,
                "sel": True, "rev": self.rev, "mi": False,
            }],
        }

    def presets(self):
        """presets.json: one preset per effect."""
        out = {"0": {}}
        for fx, name in enumerate(self.names):
            out[str(fx + 1)] = {"n": name, "on": True,
                                "seg": [{"id": 0, "fx": fx}]}
        return out

    def _apply_preset(self, ps):
        """Activate a preset (= effect) by ID."""
        if ps == "r":  # random preset
            return
        ps = int(ps)
        if not 1 <= ps <= len(self.names):
            return
        fx = ps - 1
        if not self.on:
            self.on = True
            self.changed = True
        if fx != self.fx:
            self.fx = fx
            self.changed = True

    def apply(self, d):
        """Apply a (partial) WLED state document."""
        if d.get("ps") not in (-1, None):
            self._apply_preset(d["ps"])
        if "on" in d:
            on = d["on"]
            if on == "t":
                on = not self.on
            on = bool(on)
            if on != self.on:
                self.on = on
                self.changed = True
        if "bri" in d:
            b = int(d["bri"])
            if b > 0:
                self.strip.brightness = max(0, min(255, b)) / 255.0
        nl = d.get("nl")
        if isinstance(nl, dict):
            if "dur" in nl:
                self.nl["dur"] = max(1, min(255, int(nl["dur"])))
            if "mode" in nl:
                self.nl["mode"] = max(0, min(3, int(nl["mode"])))
            if "tbri" in nl:
                self.nl["tbri"] = max(0, min(255, int(nl["tbri"])))
            if "on" in nl:
                value = nl["on"]
                if value == "t":
                    value = not self.nl["on"]
                value = bool(value)
                if value and not self.nl["on"]:
                    self._nl_start = ticks_ms()
                    self._nl_from = self.bri
                    if not self.on:  # WLED turns the light on with it
                        self.on = True
                        self.changed = True
                self.nl["on"] = value

        seg = d.get("seg")
        if isinstance(seg, dict):
            seg = [seg]
        for s in seg or []:
            if s.get("id", 0) != 0:
                continue
            # With a single segment, its on/off is the master on/off
            if "on" in s and "on" not in d:
                on = s["on"]
                if on == "t":
                    on = not self.on
                on = bool(on)
                if on != self.on:
                    self.on = on
                    self.changed = True
            fx = self.fx
            if "fx" in s:
                fx = int(s["fx"])
            if "col" in s and s["col"]:
                c = s["col"][0]
                if isinstance(c, (list, tuple)) and len(c) >= 3:
                    c = [max(0, min(255, int(v))) for v in c[:3]]
                    if c != self.color:
                        self.color = c
                        self.changed = True
                        # The effects have their own colours: picking a
                        # colour (HA colour wheel, web UI) means Solid
                        if "fx" not in s:
                            fx = FX_SOLID
            if 0 <= fx < len(self.names) and fx != self.fx:
                self.fx = fx
                self.changed = True
                if "frz" not in s:  # a newly chosen effect should run
                    self.frz = False
            if "frz" in s:
                frz = s["frz"]
                if frz == "t":
                    frz = not self.frz
                self.frz = bool(frz)
            if "rev" in s:
                rev = s["rev"]
                if rev == "t":
                    rev = not self.rev
                self.rev = bool(rev)
            if "sx" in s:
                self.sx = max(0, min(255, int(s["sx"])))
            if "ix" in s:
                self.ix = max(0, min(255, int(s["ix"])))
            # Segment brightness is always reported as 255 and HA sends 255
            # for a single segment (the real value goes to the master "bri"),
            # so it is ignored.

    # ---------------- HTTP ----------------

    def route(self, method, path, body):
        path = path.split("?")[0].rstrip("/") or "/"
        if method == "POST" and path in (
                "/json/state", "/json", "/json/si"):
            try:
                data = json.loads(body)
                verbose = bool(data.pop("v", False))
                self.apply(data)
            except (ValueError, TypeError, KeyError):
                return 400, {"error": 10}

            if verbose:
                if path == "/json":
                    return 200, {
                        "state": self.state(),
                        "info": self.info(),
                        "effects": self.names,
                        "palettes": ["Default"],
                    }
                if path == "/json/si":
                    return 200, {
                        "state": self.state(),
                        "info": self.info(),
                    }
                return 200, self.state()

            return 200, {"success": True}
        if method != "GET":
            return 405, {"error": 405}
        if path == "/json":
            return 200, {"state": self.state(), "info": self.info(),
                         "effects": self.names, "palettes": ["Default"]}
        if path == "/json/si":
            return 200, {"state": self.state(), "info": self.info()}
        if path == "/json/fxdata":
            return 200, [""] * len(self.names)
        if path == "/json/cfg":
            return 200, {
                "rev": 1,
                "hw": {
                    "led": {
                        "total": self.num_leds,
                        "maxseg": 1,
                    }
                },
                "light": {
                    "scale": 255,
                },
                "wifi": {
                    "ap": {"ssid": ""},
                    "sta": {"ssid": ""},
                },
                "if": {},
            }
        if path == "/json/state":
            return 200, self.state()
        if path == "/json/info":
            return 200, self.info()
        if path == "/json/effects":
            return 200, self.names
        if path == "/json/palettes":
            return 200, ["Default"]
        if path == "/presets.json":
            return 200, self.presets()
        return 404, {"error": 404}

    def _handle(self, conn):
        conn.settimeout(0.5)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 4096:
            chunk = conn.recv(512)
            if not chunk:
                return
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        length = 0
        for line in lines[1:]:
            k, _, v = line.partition(":")
            if k.strip().lower() == "content-length":
                length = int(v.strip())
        if method in ("GET", "HEAD") and path.split("?")[0] in (
                "/", "/index.htm", "/index.html"):
            self._send_file(conn, "index.htm", method == "HEAD")
            return
        if method == "GET" and path.split("?")[0] == "/reset":
            # HA "Restart" button
            conn.sendall(b"HTTP/1.1 200 X\r\nContent-Type: text/plain\r\n"
                         b"Content-Length: 9\r\nConnection: close\r\n\r\nRebooting")
            conn.close()
            print("WLED: /reset requested, rebooting")
            time.sleep(0.5)
            import machine
            machine.reset()
        if method == "OPTIONS":
            conn.sendall(b"HTTP/1.1 204 X\r\nAccess-Control-Allow-Origin: *\r\n"
                         b"Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
                         b"Access-Control-Allow-Headers: *\r\nContent-Length: 0\r\n"
                         b"Connection: close\r\n\r\n")
            return
        if length > 4096:
            payload = json.dumps({"error": 413}).encode()
            status = 413
        else:
            while len(body) < length:
                chunk = conn.recv(512)
                if not chunk:
                    break
                body += chunk
            status, obj = self.route(method, path, body.decode())
            payload = json.dumps(obj).encode()
        conn.sendall(
            ("HTTP/1.1 %d X\r\nContent-Type: application/json\r\n"
             "Access-Control-Allow-Origin: *\r\nContent-Length: %d\r\n"
             "Connection: close\r\n\r\n" % (status, len(payload))).encode()
            + payload)

    def _send_file(self, conn, name, head_only=False):
        """Stream a file from flash in small chunks (keeps RAM use low)."""
        try:
            f = open(name, "rb")
        except OSError:
            body = b"index.htm is missing on the board. API: /json"
            conn.sendall(b"HTTP/1.1 404 X\r\nContent-Type: text/plain\r\n"
                         b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)
                         + body)
            return
        try:
            f.seek(0, 2)
            size = f.tell()
            f.seek(0)
            conn.sendall(b"HTTP/1.1 200 X\r\nContent-Type: text/html; charset=utf-8\r\n"
                         b"Content-Length: %d\r\nConnection: close\r\n\r\n" % size)
            while not head_only:
                chunk = f.read(512)
                if not chunk:
                    break
                conn.sendall(chunk)
        finally:
            f.close()

    def set_credentials(self, ssid, password):
        """Enable reconnecting when the WiFi link is lost."""
        self._ssid = ssid
        self._password = password

    def _nl_remaining(self):
        if not self.nl["on"]:
            return -1
        total = self.nl["dur"] * 60
        return max(0, total - ticks_diff(ticks_ms(), self._nl_start) // 1000)

    def _run_nightlight(self):
        if not self.nl["on"]:
            return
        if not self.on:  # turned off by hand: nightlight is over
            self.nl["on"] = False
            return
        total = self.nl["dur"] * 60000
        k = ticks_diff(ticks_ms(), self._nl_start) / total
        tbri = self.nl["tbri"]
        if k >= 1.0:
            self.nl["on"] = False
            if tbri == 0:
                # Off, and back to the old brightness for the next "on"
                self.on = False
                self.changed = True
                self.strip.brightness = max(1, self._nl_from) / 255.0
            else:
                self.strip.brightness = tbri / 255.0
            return
        if self.nl["mode"] == 0:
            return  # instant: nothing changes until the end
        b = int(self._nl_from + (tbri - self._nl_from) * k)
        if b != self.bri:
            self.strip.brightness = max(1, b) / 255.0

    def _check_wifi(self):
        """Every few seconds: reconnect when the link is down."""
        now = ticks_ms()
        if ticks_diff(now, self._wifi_check) < 5000:
            return
        self._wifi_check = now
        w = self.wlan
        if w is None or self._ssid is None:
            return
        try:
            if w.isconnected():
                if self._wifi_lost is not None:
                    print("WiFi: reconnected", w.ifconfig())
                    self._wifi_lost = None
                return
            if self._wifi_lost is None:
                print("WiFi: link lost (status %s), reconnecting" % w.status())
                self._wifi_lost = now
            elif ticks_diff(now, self._wifi_lost) < 20000 and \
                    w.status() == 1:  # STAT_CONNECTING: give it time
                return
            try:
                w.disconnect()
            except Exception:
                pass
            w.connect(self._ssid, self._password)
            self._wifi_lost = now
        except Exception as e:
            print("WiFi: reconnect failed:", e)

    def poll(self):
        """Serve at most one pending connection; never blocks for long."""
        self._check_wifi()
        self._run_nightlight()
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        try:
            self._handle(conn)
        except Exception as e:
            print("WLED: request failed:", e)
        finally:
            conn.close()
