#!/usr/bin/env python3
"""
skyradar.py -- a GPS sky radar for any receiver that gpsd can talk to

A read-only toy that listens to gpsd's JSON socket (127.0.0.1:2947) and shows:
  * a polar "radar scope" of every satellite the receiver can see
    (centre = straight up, rim = horizon, N at top), with a sweeping beam
    and fading trails of where each satellite has drifted this session
  * per-satellite signal bars (C/N0 in dB-Hz) plus a sparkline history
  * a GPS clock: GPS-reported UTC, local time, and how far the system clock
    is from the GPS time (just displayed -- we NEVER touch the system clock)

Privacy: latitude / longitude / altitude are deliberately never shown,
logged or written to snapshots. Only sky geometry + time. Note, though, that
a shared snapshot of *real* satellite positions together with its timestamp
can still reveal an approximate location, because the sky looks different
from different places on Earth. Use --demo for pictures you want to share.

Modes:
  python3 skyradar.py                 # live curses scope in a terminal (q quits)
  python3 skyradar.py --once          # listen a few seconds, print a text report
  python3 skyradar.py --snapshot F.svg [--seconds N]
                                      # listen N s (default 20), write an SVG sky plot
  add --demo to any mode to use a synthetic sky (no gpsd or receiver needed)

Only the Python standard library is used. Nothing is sent to gpsd except the
standard ?WATCH request, so the receiver and gpsd config are left alone.
"""

import argparse
import curses
import json
import math
import random
import socket
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

HOST, PORT = "127.0.0.1", 2947

# gnssid -> (short tag, name), using gpsd's gnssid numbering. Which
# constellations show up depends on the receiver and how it is configured.
GNSS = {0: ("G", "GPS"), 1: ("S", "SBAS"), 2: ("E", "Galileo"), 3: ("B", "BeiDou"),
        4: ("I", "IMES"), 5: ("Q", "QZSS"), 6: ("R", "GLONASS"), 7: ("N", "NavIC")}
SPARK = " .:-=+*#%@"          # ASCII-only sparkline ramp (safe on any terminal)
MODES = {0: "UNKNOWN", 1: "NO FIX", 2: "2D FIX", 3: "3D FIX"}


# --------------------------------------------------------------------------
# gpsd reader: a tiny non-blocking line reader with automatic reconnect
# --------------------------------------------------------------------------
class Gpsd:
    def __init__(self):
        self.sock = None
        self.buf = b""
        self.last_try = 0.0
        self.error = "not connected yet"

    def connect(self):
        """Try to (re)connect at most once every 3 s. Returns True if connected."""
        if self.sock:
            return True
        if time.time() - self.last_try < 3:
            return False
        self.last_try = time.time()
        try:
            s = socket.create_connection((HOST, PORT), timeout=2)
            # Ask gpsd to stream JSON reports. This is read-only: WATCH only
            # subscribes this client, it does not reconfigure the device.
            s.sendall(b'?WATCH={"enable":true,"json":true}\n')
            s.setblocking(False)
            self.sock, self.buf, self.error = s, b"", None
            return True
        except OSError as e:
            self.error = "gpsd unreachable (%s)" % (e.strerror or e)
            return False

    def messages(self):
        """Yield every complete JSON object currently waiting on the socket."""
        if not self.connect():
            return
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:                      # gpsd closed the socket
                    raise OSError("gpsd closed connection")
                self.buf += chunk
        except BlockingIOError:
            pass
        except OSError as e:
            self.close(str(e))
            return
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            try:
                yield json.loads(line)
            except ValueError:
                continue

    def close(self, why="closed"):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.error = None, why


# --------------------------------------------------------------------------
# State: everything we remember about the sky (never any position data)
# --------------------------------------------------------------------------
class Sky:
    def __init__(self):
        self.sats = {}                                  # key -> latest sat dict
        self.seen_at = {}                               # key -> time last reported
        self.trail = defaultdict(lambda: deque(maxlen=400))   # key -> (el, az)
        self.snr = defaultdict(lambda: deque(maxlen=60))      # key -> ss history
        self.mode = 0
        self.gps_time = None          # datetime from latest TPV
        self.gps_rx = None            # system time when that TPV arrived
        self.dop = {}
        self.devices = []
        self.receiver_present = None  # None = unknown yet
        self.last_msg = 0.0

    @staticmethod
    def key(s):
        tag = GNSS.get(s.get("gnssid", 0), ("?", "?"))[0]
        return "%s%02d" % (tag, s.get("svid", s.get("PRN", 0)))

    def feed(self, m):
        self.last_msg = time.time()
        c = m.get("class")
        if c == "TPV":
            # Deliberately ignore lat/lon/alt fields; keep only fix mode + time.
            self.mode = m.get("mode", 0)
            t = m.get("time")
            if t:
                try:
                    self.gps_time = datetime.fromisoformat(t.replace("Z", "+00:00"))
                    self.gps_rx = time.time()
                except ValueError:
                    pass
        elif c == "SKY":
            sats = m.get("satellites") or []
            if not sats:          # gpsd interleaves DOP-only SKY reports; skip
                for k in ("hdop", "vdop", "pdop", "gdop", "tdop"):
                    if k in m:
                        self.dop[k] = m[k]
                return
            now = time.time()
            for k in ("hdop", "vdop", "pdop", "gdop", "tdop"):
                if k in m:
                    self.dop[k] = m[k]
            for s in sats:
                k = self.key(s)
                self.sats[k] = s
                self.seen_at[k] = now
                el, az = s.get("el"), s.get("az")
                if el is not None and az is not None and el >= 0:
                    tr = self.trail[k]
                    if not tr or tr[-1] != (el, az):
                        tr.append((el, az))
                self.snr[k].append(s.get("ss") or 0)
        elif c == "DEVICES":
            self.devices = m.get("devices") or []
            self.receiver_present = bool(self.devices)
        elif c == "DEVICE":
            # A DEVICE report with "activated": 0 means the receiver vanished.
            if m.get("activated") == 0:
                self.receiver_present = False
            else:
                self.receiver_present = True

    def current(self, max_age=10):
        """Satellites reported in the last few seconds, strongest first."""
        now = time.time()
        live = [(k, s) for k, s in self.sats.items() if now - self.seen_at[k] < max_age]
        return sorted(live, key=lambda ks: (-(ks[1].get("ss") or 0), ks[0]))

    def gps_now(self):
        """Best estimate of current GPS UTC, extrapolated from the last TPV."""
        if not self.gps_time:
            return None
        return self.gps_time.timestamp() + (time.time() - self.gps_rx)

    def clock_offset(self):
        """System clock minus GPS clock, in seconds (rough: ~1 s resolution
        because gpsd TPV times arrive a bit after the second ticks)."""
        if not self.gps_time:
            return None
        return self.gps_rx - self.gps_time.timestamp()

    def status(self, gpsd):
        if gpsd.sock is None:
            return gpsd.error or "gpsd unreachable"
        if self.receiver_present is False:
            return "receiver unplugged? gpsd has no device"
        if time.time() - self.last_msg > 5:
            return "gpsd quiet -- waiting for reports"
        if self.mode < 2:
            return "NO FIX -- hunting for satellites"
        return MODES.get(self.mode, "?")


# --------------------------------------------------------------------------
# --demo : a synthetic sky, so the radar can be tried without gpsd or a
# receiver, and so shareable screenshots never contain a real sky.
# --------------------------------------------------------------------------
class DemoGpsd:
    """Stand-in for Gpsd that makes up TPV/SKY reports once per second.

    The satellites are invented: each one follows a simple made-up arc
    (rising or setting along a slow azimuth drift). Nothing here comes from
    a real receiver, so demo snapshots say nothing about where you are.
    """
    sock = True                 # pretend we are connected
    error = None

    # (gnssid, svid, start elevation, start azimuth, el drift, az drift, base C/N0, used)
    SATS = [
        (0,  2, 62,  35, -0.05,  0.20, 44, True),
        (0,  5, 41, 118,  0.04,  0.15, 38, True),
        (0,  9, 18, 205,  0.06, -0.12, 31, True),
        (0, 13, 27, 290, -0.03,  0.18, 34, True),
        (0, 15, 74, 250,  0.02, -0.25, 47, True),
        (0, 20, 12,  70,  0.05,  0.10, 26, False),
        (0, 24, 50, 160, -0.04, -0.14, 40, True),
        (0, 29, 33, 330,  0.03,  0.16, 30, False),
        (6,  3, 22,  15,  0.04,  0.12, 33, True),
        (6, 11, 58,  95, -0.03, -0.10, 41, True),
        (6, 18, 15, 240,  0.05,  0.14, 24, False),
        (2,  7, 45, 310, -0.02,  0.11, 36, True),
        (2, 19, 20, 140,  0.03, -0.15, 28, False),
        (1, 133, 38, 205, 0.0,   0.0,  30, False),   # SBAS sats sit still
        (1, 135, 35, 222, 0.0,   0.0,  27, False),
    ]

    def __init__(self):
        self.start = time.time()
        self.last = 0.0
        self.rnd = random.Random(11)

    def messages(self):
        now = time.time()
        if now - self.last < 1.0:
            return
        self.last = now
        t = now - self.start
        sats = []
        for gnssid, svid, el0, az0, del_, daz, ss0, used in self.SATS:
            el = max(2.0, min(88.0, el0 + del_ * t))
            az = (az0 + daz * t) % 360
            ss = max(0, ss0 + self.rnd.randint(-2, 2) - int((30 - el) / 6) if el < 30 else ss0 + self.rnd.randint(-2, 2))
            sats.append({"gnssid": gnssid, "svid": svid, "el": int(round(el)),
                         "az": int(round(az)), "ss": ss, "used": used})
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        yield {"class": "DEVICES", "devices": [{"path": "demo"}]}
        yield {"class": "TPV", "mode": 3, "time": stamp}
        yield {"class": "SKY", "hdop": 0.9, "pdop": 1.6, "satellites": sats}

    def close(self, why="closed"):
        pass


def make_source(demo):
    return DemoGpsd() if demo else Gpsd()


def place_labels(items, obstacles=()):
    """Pick a label position for each satellite so labels overlap as little
    as possible. items: (x, y, radius, text). Returns [(lx, ly, anchor)].

    Tries a few spots around each dot (right, left, above, below, diagonals)
    and keeps the first that hits no other label, dot or reserved spot
    (such as the N/E/S/W letters). Falls back to the usual right-hand spot.
    """
    placed = [list(o) for o in obstacles]
    dots = [(x, y, r) for x, y, r, _ in items]
    out = []
    for x, y, r, text in items:
        w, h = 7.3 * len(text), 12.0          # rough monospace label box
        g = r + 3
        cands = [
            (x + g, y + 4, "start"),
            (x - g, y + 4, "end"),
            (x, y - g - 2, "middle"),
            (x, y + g + h - 2, "middle"),
            (x + g * 0.8, y - g * 0.8, "start"),
            (x - g * 0.8, y - g * 0.8, "end"),
            (x + g * 0.8, y + g * 0.8 + h - 4, "start"),
            (x - g * 0.8, y + g * 0.8 + h - 4, "end"),
        ]
        best = None
        for lx, ly, anchor in cands:
            x0 = lx if anchor == "start" else (lx - w if anchor == "end" else lx - w / 2)
            box = (x0, ly - h + 2, x0 + w, ly + 2)
            clash = any(box[0] < p[2] and p[0] < box[2] and box[1] < p[3] and p[1] < box[3] for p in placed)
            clash = clash or any(
                not (dx == x and dy == y) and
                box[0] - dr < dx < box[2] + dr and box[1] - dr < dy < box[3] + dr
                for dx, dy, dr in dots)
            if not clash:
                best = (lx, ly, anchor, box)
                break
        if best is None:
            lx, ly, anchor = cands[0]
            best = (lx, ly, anchor, (lx, ly - h + 2, lx + w, ly + 2))
        placed.append(list(best[3]))
        out.append(best[:3])
    return out


def spark(hist, width):
    vals = list(hist)[-width:]
    out = []
    for v in vals:
        i = int(max(0, min(50, v)) / 50 * (len(SPARK) - 1))
        out.append(SPARK[i])
    return "".join(out).rjust(width)


def polar_xy(el, az, r):
    """Elevation/azimuth -> x,y offset in a circle of radius r (N up, E right)."""
    rr = r * (90 - el) / 90.0
    a = math.radians(az)
    return rr * math.sin(a), -rr * math.cos(a)


def listen(sky, seconds, demo=False):
    g = make_source(demo)
    end = time.time() + seconds
    while time.time() < end:
        for m in g.messages():
            sky.feed(m)
        time.sleep(0.1)
    return g


# --------------------------------------------------------------------------
# --once : plain text report (handy for checking things without a terminal UI)
# --------------------------------------------------------------------------
def report(seconds, demo=False):
    sky = Sky()
    g = listen(sky, seconds, demo)
    print("skyradar  --  %s%s" % ("DEMO synthetic sky -- " if demo else "", sky.status(g)))
    gn = sky.gps_now()
    if gn:
        print("GPS UTC   %s" % datetime.fromtimestamp(gn, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        print("sys-GPS   %+.1f s (display only; system clock untouched)" % sky.clock_offset())
    cur = sky.current()
    used = sum(1 for _, s in cur if s.get("used"))
    print("sats      %d seen, %d used   hdop=%s pdop=%s" % (len(cur), used, sky.dop.get("hdop", "-"), sky.dop.get("pdop", "-")))
    for k, s in cur:
        ss = s.get("ss") or 0
        print("  %s %s el %3s az %3s  %2d dB-Hz %-25s %s" % (
            "*" if s.get("used") else " ", k, s.get("el", "?"), s.get("az", "?"),
            ss, "#" * int(ss / 2), spark(sky.snr[k], 12)))
    return 0 if cur else 1


# --------------------------------------------------------------------------
# --snapshot : SVG sky plot (no coordinates, just sky + signal; see the
# privacy note in the module docstring before sharing a real one)
# --------------------------------------------------------------------------
def snapshot(path, seconds, demo=False):
    sky = Sky()
    g = listen(sky, seconds, demo)
    # Extra height at the bottom keeps the footer (H - 18) clear of the
    # southern compass label, whose baseline is below the outer ring.
    W, H, cx, cy, R = 900, 596, 280, 290, 230
    col = {"G": "#39ff14", "R": "#ff3df5", "S": "#ffd400", "Q": "#00e5ff", "E": "#4d7cff", "B": "#ff7a00"}
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" font-family="monospace">' % (W, H),
         '<rect width="100%" height="100%" fill="#05070a"/>',
         '<text x="20" y="32" fill="#39ff14" font-size="22">SKYRADAR</text>',
         '<text x="560" y="32" fill="#39ff14" font-size="16">%s</text>'
         % ("DEMO: synthetic sky" if demo else "gpsd satellite sky")]
    for e in (0, 30, 60):                                 # elevation rings
        o.append('<circle cx="%d" cy="%d" r="%.1f" fill="none" stroke="#174d1a" stroke-width="1.5"/>' % (cx, cy, R * (90 - e) / 90))
        o.append('<text x="%d" y="%.1f" fill="#2f7a33" font-size="11">%d&#176;</text>' % (cx + 3, cy - R * (90 - e) / 90 + 12, e))
    for a in range(0, 360, 30):                           # azimuth spokes
        x, y = polar_xy(0, a, R)
        o.append('<line x1="%d" y1="%d" x2="%.1f" y2="%.1f" stroke="#0f3312"/>' % (cx, cy, cx + x, cy + y))
    compass = []
    for lbl, a in (("N", 0), ("E", 90), ("S", 180), ("W", 270)):
        x, y = polar_xy(-8, a, R)
        o.append('<text x="%.1f" y="%.1f" fill="#7dff6b" font-size="16" text-anchor="middle">%s</text>' % (cx + x, cy + y + 6, lbl))
        compass.append((cx + x - 9, cy + y - 8, cx + x + 9, cy + y + 9))   # keep sat labels off these
    cur = sky.current()
    for k, s in cur:                                      # trails, then sats
        c = col.get(k[0], "#ccc")
        pts = [polar_xy(el, az, R) for el, az in sky.trail[k]]
        if len(pts) > 1:
            o.append('<polyline fill="none" stroke="%s" stroke-opacity=".35" points="%s"/>' % (c, " ".join("%.1f,%.1f" % (cx + x, cy + y) for x, y in pts)))
    drawn = []
    for k, s in cur:
        if s.get("el") is None or s.get("az") is None or s["el"] < 0:
            continue
        c = col.get(k[0], "#ccc")
        x, y = polar_xy(s["el"], s["az"], R)
        rad = 4 + (s.get("ss") or 0) / 6
        fill = c if s.get("used") else "none"
        o.append('<circle cx="%.1f" cy="%.1f" r="%.1f" fill="%s" stroke="%s" stroke-width="2"/>' % (cx + x, cy + y, rad, fill, c))
        drawn.append((k, s, c, cx + x, cy + y, rad))
    labels = place_labels([(x, y, rad, k) for k, s, c, x, y, rad in drawn], compass)
    for (k, s, c, x, y, rad), (lx, ly, anchor) in zip(drawn, labels):
        o.append('<text x="%.1f" y="%.1f" fill="%s" font-size="12" text-anchor="%s">%s</text>' % (lx, ly, c, anchor, k))
    # signal bar panel
    bx, by = 560, 70
    o.append('<text x="%d" y="%d" fill="#7dff6b" font-size="14">C/N0 dB-Hz   (filled = used in fix)</text>' % (bx, by))
    for i, (k, s) in enumerate(cur[:18]):
        y = by + 18 + i * 22
        ss = s.get("ss") or 0
        c = col.get(k[0], "#ccc")
        o.append('<text x="%d" y="%d" fill="%s" font-size="13">%s</text>' % (bx, y + 11, c, k))
        o.append('<rect x="%d" y="%d" width="%.1f" height="13" fill="%s" fill-opacity="%s"/>' % (bx + 40, y, ss * 5, c, "1" if s.get("used") else ".35"))
        o.append('<text x="%.1f" y="%d" fill="#aaa" font-size="11">%d</text>' % (bx + 46 + ss * 5, y + 11, ss))
    used = sum(1 for _, s in cur if s.get("used"))
    gn = sky.gps_now()
    tline = datetime.fromtimestamp(gn, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if gn else "no GPS time"
    status = ("DEMO synthetic sky" if demo else sky.status(g))
    o.append('<text x="20" y="%d" fill="#39ff14" font-size="14">%s | %s | %d seen / %d used | hdop %s</text>' % (
        H - 18, status, tline, len(cur), used, sky.dop.get("hdop", "-")))
    o.append('</svg>')
    with open(path, "w") as f:
        f.write("\n".join(o))
    print("wrote %s (%d satellites, %s)" % (path, len(cur), sky.status(g)))
    return 0


# --------------------------------------------------------------------------
# live curses scope
# --------------------------------------------------------------------------
def scope(stdscr, demo=False):
    curses.curs_set(0)
    stdscr.nodelay(True)
    colors = {}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        for i, (tag, c) in enumerate((("G", curses.COLOR_GREEN), ("R", curses.COLOR_MAGENTA),
                                      ("S", curses.COLOR_YELLOW), ("Q", curses.COLOR_CYAN),
                                      ("E", curses.COLOR_BLUE), ("B", curses.COLOR_RED),
                                      ("dim", curses.COLOR_GREEN)), start=1):
            curses.init_pair(i, c, bg)
            colors[tag] = curses.color_pair(i)
    dim = colors.get("dim", 0) | curses.A_DIM
    g, sky = make_source(demo), Sky()
    beam = 0.0
    while True:
        ch = stdscr.getch()
        if ch in (ord("q"), ord("Q"), 27):
            return
        for m in g.messages():
            sky.feed(m)
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        def put(y, x, s, a=0):
            if 0 <= y < h and 0 <= x < w - 1:
                try:
                    stdscr.addstr(y, x, s[: max(0, w - 1 - x)], a)
                except curses.error:
                    pass

        # radar geometry: terminal cells are ~2x tall, so x radius = 2*y radius
        ry = max(4, min(h - 4, (w - 44) // 2) // 2)
        rx = ry * 2
        cy, cx = 2 + ry, 2 + rx
        for e in (0, 30, 60):                             # rings
            for a in range(0, 360, 4 if e == 0 else 8):
                x, y = polar_xy(e, a, 1)
                put(int(round(cy + y * ry)), int(round(cx + x * rx)), ".", dim)
        for lbl, a in (("N", 0), ("E", 90), ("S", 180), ("W", 270)):
            x, y = polar_xy(-12, a, 1)
            put(int(round(cy + y * ry)), int(round(cx + x * rx)), lbl, curses.A_BOLD)
        beam = (beam + 6) % 360                           # sweeping beam
        for f in range(1, 20):
            x, y = polar_xy(90 - f * 4.5, beam, 1)
            put(int(round(cy + y * ry)), int(round(cx + x * rx)), "/-\\|"[int(beam / 45) % 4], dim)
        cur = sky.current()
        for k, s in cur:                                  # trails
            for el, az in list(sky.trail[k])[:-1]:
                x, y = polar_xy(el, az, 1)
                put(int(round(cy + y * ry)), int(round(cx + x * rx)), "\u00b7" if sys.stdout.encoding.lower().startswith("utf") else ".", colors.get(k[0], 0) | curses.A_DIM)
        for k, s in cur:                                  # satellites
            if s.get("el") is None or s.get("az") is None or s["el"] < 0:
                continue
            x, y = polar_xy(s["el"], s["az"], 1)
            yy, xx = int(round(cy + y * ry)), int(round(cx + x * rx))
            # brighten satellites the beam just swept past
            near = (beam - s["az"]) % 360 < 40
            attr = colors.get(k[0], 0) | (curses.A_BOLD if s.get("used") or near else 0)
            put(yy, xx, ("[%s]" if s.get("used") else " %s ") % k, attr)
        # side panel
        px = cx + rx + 5
        put(0, 1, " SKYRADAR  gpsd " + ("[DEMO] " if demo else ""), curses.A_REVERSE)
        st = sky.status(g)
        put(0, 30, st, curses.A_BOLD | (colors.get("G", 0) if sky.mode >= 2 else colors.get("B", 0)))
        gn = sky.gps_now()
        if gn:
            put(2, px, "GPS UTC  " + datetime.fromtimestamp(gn, timezone.utc).strftime("%H:%M:%S"), curses.A_BOLD)
            put(3, px, "local    " + datetime.fromtimestamp(gn).strftime("%H:%M:%S %Z").strip())
            put(4, px, "sys-GPS  %+.1f s" % sky.clock_offset())
        else:
            put(2, px, "GPS UTC  --:--:--")
        used = sum(1 for _, s in cur if s.get("used"))
        put(5, px, "sats %d seen / %d used  hdop %s" % (len(cur), used, sky.dop.get("hdop", "-")))
        put(7, px, "sat  dB  signal          history", curses.A_UNDERLINE)
        for i, (k, s) in enumerate(cur[: max(0, h - 10)]):
            ss = s.get("ss") or 0
            a = colors.get(k[0], 0) | (curses.A_BOLD if s.get("used") else 0)
            put(8 + i, px, "%s %2d %-14s %s" % (k, ss, "|" * int(ss / 3.5), spark(sky.snr[k], 12)), a)
        put(h - 1, 1, "[brackets] = used in fix   trails = this session   q = quit   (position intentionally hidden)", dim)
        stdscr.refresh()
        time.sleep(0.15)


def main():
    ap = argparse.ArgumentParser(description="read-only gpsd sky radar")
    ap.add_argument("--once", action="store_true", help="print a text report and exit")
    ap.add_argument("--snapshot", metavar="FILE.svg", help="write an SVG sky plot and exit")
    ap.add_argument("--seconds", type=float, default=None, help="listen time for --once/--snapshot")
    ap.add_argument("--demo", action="store_true", help="synthetic sky; no gpsd or receiver needed")
    a = ap.parse_args()
    if a.snapshot:
        return snapshot(a.snapshot, a.seconds or 20, a.demo)
    if a.once:
        return report(a.seconds or 4, a.demo)
    try:
        curses.wrapper(scope, a.demo)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
