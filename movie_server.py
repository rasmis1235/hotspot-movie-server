#!/usr/bin/env python3
"""
Hotspot Movie Server
====================

Stream every video in a folder to phones, tablets and TVs on the same
network (for example a laptop's Mobile Hotspot). No installs, no accounts:
pure Python 3 standard library.

  * Web page      http://<laptop-ip>:8000/            (tap a movie to play)
  * VLC playlist  http://<laptop-ip>:8000/playlist.m3u
  * DLNA / UPnP   shows up by itself in VLC "Local Network", smart TVs, Kodi...

  * Status        http://<laptop-ip>:8000/status  (hotspot band, link quality)

Streaming adapts by itself: chunk size grows or shrinks with how fast the
phone takes data, the disk is read ahead while the network sends, and on
Windows Mobile Hotspot the WiFi band follows the phone: 5 GHz when it is close
(faster), 2.4 GHz when it is far (longer range).

Usage:
  python movie_server.py [FOLDER] [--port 8000] [--name "Movies"] [--no-dlna]
                         [--band auto|2.4|5|off]

FOLDER defaults to the folder this script is in.
"""

import argparse
import base64
import ctypes
import html
import json
import mimetypes
import os
import queue
import random
import socket
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlparse
from xml.sax.saxutils import escape as xesc, quoteattr

VERSION = "1.2.1"
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".wmv",
             ".flv", ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp"}
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa", ".sub"}

# Adaptive streaming: chunk size moves between these as the phone speeds up
# or slows down. Small chunks keep seeking snappy, big ones keep 4K fed.
CHUNK_MIN = 64 * 1024
CHUNK_START = 256 * 1024
CHUNK_MAX = 4 * 1024 * 1024
PREFETCH = 4                      # chunks read ahead from disk per stream
SNDBUF = 4 * 1024 * 1024          # socket send buffer
IDLE_TIMEOUT = 120                # close idle keep-alive connections (s)

# A phone that hangs up mid-request (seek, pause, app closed) is normal.
QUIET_ERRORS = (ConnectionError, TimeoutError, socket.timeout)

mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("video/mp2t", ".ts")
mimetypes.add_type("video/mp2t", ".m2ts")
mimetypes.add_type("text/vtt", ".vtt")
mimetypes.add_type("text/srt", ".srt")


class Config:
    root = ""
    port = 8000
    name = "Movies"
    udn = ""
    dlna = True
    band = "off"


CFG = Config()
SSDP = None  # the running SSDPServer, if any


# --------------------------------------------------------------------------
# Library helpers
# --------------------------------------------------------------------------

def is_video(name):
    return os.path.splitext(name)[1].lower() in VIDEO_EXT


def visible(name):
    return not name.startswith(".")


def list_videos():
    """All videos below the root, as (relative_path, size)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(CFG.root):
        dirnames[:] = [d for d in dirnames if visible(d)]
        for f in filenames:
            if visible(f) and is_video(f):
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, CFG.root).replace(os.sep, "/")
                try:
                    out.append((rel, os.path.getsize(full)))
                except OSError:
                    pass
    out.sort(key=lambda x: x[0].lower())
    return out


def safe_path(rel):
    """Resolve a relative path inside the root, or None if it escapes."""
    full = os.path.realpath(os.path.join(CFG.root, rel))
    try:
        if os.path.commonpath([CFG.root, full]) != CFG.root:
            return None
    except ValueError:
        return None
    return full


def has_videos(folder):
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if visible(d)]
        if any(visible(f) and is_video(f) for f in filenames):
            return True
    return False


def list_dir(rel):
    """Direct children of a folder: ([sub-folder rel paths], [(video rel, size)])."""
    full = safe_path(rel) if rel else CFG.root
    folders, files = [], []
    if not full or not os.path.isdir(full):
        return folders, files
    try:
        entries = sorted(os.scandir(full), key=lambda e: e.name.lower())
    except OSError:
        return folders, files
    for e in entries:
        if not visible(e.name):
            continue
        child = f"{rel}/{e.name}" if rel else e.name
        try:
            if e.is_dir():
                if has_videos(e.path):
                    folders.append(child)
            elif is_video(e.name):
                files.append((child, e.stat().st_size))
        except OSError:
            pass
    return folders, files


def subtitle_for(rel):
    """A subtitle file sitting next to the video with the same name, if any."""
    base = os.path.splitext(rel)[0]
    for ext in (".srt", ".vtt"):
        full = safe_path(base + ext)
        if full and os.path.isfile(full):
            return base + ext
    return None


def nice_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def nice_name(rel):
    name = os.path.basename(rel)
    if is_video(name):
        name = os.path.splitext(name)[0]
    return name.replace(".", " ").replace("_", " ")


def mime_of(path):
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


# --------------------------------------------------------------------------
# Network helpers
# --------------------------------------------------------------------------

def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except socket.gaierror:
        pass
    try:  # finds the main interface on Linux/macOS; sends no packets
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    ips = {ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254.")}
    # Windows Mobile Hotspot address (192.168.137.x) first
    return sorted(ips, key=lambda ip: (not ip.startswith("192.168.137."), ip))


def ip_towards(remote_ip):
    """Our own IP on the interface that reaches remote_ip (sends no packets)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((remote_ip, 1900))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        ips = local_ips()
        return ips[0] if ips else "127.0.0.1"


# --------------------------------------------------------------------------
# Live statistics: what each phone is pulling, and how good its link is
# --------------------------------------------------------------------------

class ClientStats:
    def __init__(self):
        self.lock = threading.Lock()
        self.samples = deque()      # (time, bytes) of the last few seconds
        self.total = 0
        self.last_send = 0.0
        self.streams = 0            # open video responses
        self.chunk = CHUNK_START
        # link quality from ICMP bursts: (sent, received, [rtts]), ~30 s
        self.rounds = deque(maxlen=8)

    def sent(self, n, chunk):
        now = time.monotonic()
        with self.lock:
            self.total += n
            self.last_send = now
            self.chunk = chunk
            self.samples.append((now, n))
            while self.samples and now - self.samples[0][0] > 5:
                self.samples.popleft()

    def rate(self):
        """Bytes per second over the last 5 seconds."""
        now = time.monotonic()
        with self.lock:
            return sum(n for t, n in self.samples if now - t <= 5) / 5

    def loss(self):
        sent = sum(r[0] for r in self.rounds)
        return 1 - sum(r[1] for r in self.rounds) / sent if sent else None

    def rtt(self):
        """Round-trip floor (25th percentile). Phones in WiFi power save
        answer some pings 100-300 ms late even at arm's length; the floor
        ignores those and rises only when the radio link itself is slow."""
        vals = sorted(v for r in self.rounds for v in r[2])
        return vals[len(vals) // 4] if vals else None

    def quality(self):
        """'strong', 'ok', 'weak' or 'unknown' from recent ICMP rounds."""
        if len(self.rounds) < 3:
            return "unknown"
        loss, rtt = self.loss(), self.rtt()
        if rtt is None or loss >= 0.15 or rtt >= 40:
            return "weak"
        if loss <= 0.05 and rtt <= 6:
            return "strong"
        return "ok"

    def summary(self):
        loss, rtt = self.loss(), self.rtt()
        return {"quality": self.quality(),
                "rtt_ms": None if rtt is None else round(rtt, 1),
                "loss_pct": None if loss is None else round(loss * 100, 1),
                "rate_mbps": round(self.rate() * 8 / 1e6, 1),
                "chunk_kb": self.chunk // 1024,
                "streams": self.streams,
                "sent_mb": round(self.total / 1e6, 1)}


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = {}

    def client(self, ip):
        with self.lock:
            c = self.clients.get(ip)
            if c is None:
                c = self.clients[ip] = ClientStats()
            return c

    def idle_for(self):
        """Seconds since any phone last received video data."""
        with self.lock:
            last = max((c.last_send for c in self.clients.values()), default=0.0)
            busy = any(c.streams for c in self.clients.values())
        return 0.0 if busy and time.monotonic() - last < 5 else time.monotonic() - last


STATS = Stats()


# --- ICMP echo without admin rights (Windows iphlpapi) ----------------------

class _IpOptions(ctypes.Structure):
    _fields_ = [("Ttl", ctypes.c_ubyte), ("Tos", ctypes.c_ubyte),
                ("Flags", ctypes.c_ubyte), ("OptionsSize", ctypes.c_ubyte),
                ("OptionsData", ctypes.c_void_p)]


class _EchoReply(ctypes.Structure):
    _fields_ = [("Address", ctypes.c_ulong), ("Status", ctypes.c_ulong),
                ("RoundTripTime", ctypes.c_ulong), ("DataSize", ctypes.c_ushort),
                ("Reserved", ctypes.c_ushort), ("Data", ctypes.c_void_p),
                ("Options", _IpOptions)]


class Pinger:
    def __init__(self):
        self.ok = False
        if os.name != "nt":
            return
        try:
            api = ctypes.WinDLL("iphlpapi")
            api.IcmpCreateFile.restype = ctypes.c_void_p
            api.IcmpSendEcho.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
                                         ctypes.c_ushort, ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_ulong, ctypes.c_ulong]
            api.IcmpSendEcho.restype = ctypes.c_ulong
            self.api = api
            self.handle = api.IcmpCreateFile()
            self.payload = ctypes.create_string_buffer(b"hotspot-movie-server" * 2)
            self.ok = bool(self.handle) and self.handle != ctypes.c_void_p(-1).value
        except (OSError, AttributeError):
            self.ok = False

    def ping(self, ip, timeout_ms=300):
        """Round trip time in ms, or None if no reply."""
        size = len(self.payload) - 1
        buf = ctypes.create_string_buffer(ctypes.sizeof(_EchoReply) + size + 64)
        dest = int.from_bytes(socket.inet_aton(ip), "little")
        n = self.api.IcmpSendEcho(self.handle, dest, self.payload, size, None,
                                  buf, len(buf), timeout_ms)
        if not n:
            return None
        reply = _EchoReply.from_buffer(buf)
        return float(reply.RoundTripTime) if reply.Status == 0 else None

    def burst(self, ip, count=10):
        """A short burst: the first echo wakes the phone's WiFi from power
        save, the rest measure the link. Returns (sent, received, [rtts])."""
        self.ping(ip, 500)
        rtts = [r for r in (self.ping(ip, 500) for _ in range(count)) if r is not None]
        return count, len(rtts), rtts


# --- Windows Mobile Hotspot control (WinRT through Windows PowerShell) ------

BANDS = {"2.4": "TwoPointFourGigahertz", "5": "FiveGigahertz", "6": "SixGigahertz"}
BAND_NAMES = {"TwoPointFourGigahertz": "2.4 GHz", "FiveGigahertz": "5 GHz",
              "SixGigahertz": "6 GHz", "Auto": "Auto"}

PS_HOTSPOT = r"""
$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $ext = [System.WindowsRuntimeSystemExtensions].GetMethods() | ? { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 }
  $opM = ($ext | ? { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  $actM = ($ext | ? { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' })[0]
  [void][Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]
  [void][Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]
  function Op($o) { $t = $opM.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]).Invoke($null, @($o)); [void]$t.Wait(30000); $t.Result }
  function Act($a) { $t = $actM.Invoke($null, @($a)); [void]$t.Wait(30000) }
  $p = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
  if (-not $p) { $p = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles() | Select-Object -First 1 }
  $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
  $want = '__BAND__'
  $msg = ''
  $failed = $false
  function SetBand($b) {
    $cfg = $m.GetCurrentAccessPointConfiguration()
    $cfg.Band = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::$b
    Act $m.ConfigureAccessPointAsync($cfg)
  }
  function Restart {
    # Windows turns the hotspot off when its settings change; start it again.
    if ("$($m.TetheringOperationalState)" -eq 'On') { [void](Op $m.StopTetheringAsync()); Start-Sleep -Milliseconds 800 }
    $res = $null
    for ($i = 0; $i -lt 3; $i++) {
      $res = Op $m.StartTetheringAsync()
      if ("$($res.Status)" -eq 'Success') { break }
      Start-Sleep -Seconds 2
    }
    $res
  }
  if ($want) {
    $old = "$($m.GetCurrentAccessPointConfiguration().Band)"
    $wasOn = "$($m.TetheringOperationalState)" -ne 'Off'
    if ($old -ne $want) {
      SetBand $want
      if ($wasOn) {
        $r = Restart
        if ("$($r.Status)" -ne 'Success') {
          # The adapter claims the band but cannot start on it (for example an
          # Intel card that may not start 5 GHz until it has seen a 5 GHz
          # network). Go back to the band that worked.
          $failed = $true
          $msg = "$($r.Status) $($r.AdditionalErrorMessage)".Trim()
          SetBand $old
          $r2 = Restart
          $msg += "; back on $old`: $($r2.Status)"
        }
      }
    }
  }
  $c = $m.GetCurrentAccessPointConfiguration()
  $sup = @('TwoPointFourGigahertz', 'FiveGigahertz', 'SixGigahertz') | ? { $c.IsBandSupported([Windows.Networking.NetworkOperators.TetheringWiFiBand]::$_) }
  $cl = @(foreach ($x in $m.GetTetheringClients()) { @{ mac = "$($x.MacAddress)"; names = @($x.HostNames | % { "$($_.DisplayName)" }) } })
  @{ ok = $true; state = "$($m.TetheringOperationalState)"; band = "$($c.Band)"; ssid = "$($c.Ssid)";
     supported = @($sup); clients = $cl; msg = $msg; failed = $failed } | ConvertTo-Json -Depth 4 -Compress
} catch { @{ ok = $false; error = "$_" } | ConvertTo-Json -Compress }
"""


def hotspot(band=""):
    """Read the Windows Mobile Hotspot state; with band, switch to it first
    (connected phones drop for a few seconds and reconnect by themselves)."""
    if os.name != "nt":
        return {"ok": False, "error": "Mobile Hotspot control needs Windows"}
    script = PS_HOTSPOT.replace("__BAND__", band)
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", enc],
            capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        lines = [ln for ln in out.stdout.strip().splitlines() if ln.startswith("{")]
        return json.loads(lines[-1]) if lines else {"ok": False, "error": out.stderr.strip()[:200]}
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"ok": False, "error": str(e)}


def client_ips(status):
    ips = []
    for c in status.get("clients") or []:
        for n in c.get("names") or []:
            try:
                socket.inet_aton(n)
                if n.count(".") == 3:
                    ips.append(n)
            except OSError:
                pass
    return ips


class BandManager(threading.Thread):
    """Keeps the hotspot on the best band for where the phones are.

    5 GHz is faster but reaches less far; 2.4 GHz goes through walls. Every few
    seconds each connected phone gets a short ICMP burst. Then:
      * on 5 GHz, if any phone stays weak (loss >= 15 % or RTT floor >= 40 ms)
        for 30 s, drop to 2.4 GHz right away - playback is already stuttering;
      * on 2.4 GHz, if every phone stays strong (loss <= 5 %, RTT floor <= 6 ms)
        for 2 min and nothing is playing, try 5 GHz. If a phone does not come
        back or is weak on 5 GHz, go back to 2.4 GHz and wait longer
        (10 min, 20, 40 ... up to 2 h) before trying again.
    Switching restarts the hotspot, so phones drop for ~5-15 s; upgrades
    therefore only happen while nothing is streaming.
    """

    PROBE_EVERY = 4
    STATUS_EVERY = 15
    WEAK_FOR = 30
    STRONG_FOR = 120
    IDLE_FOR = 20
    MIN_GAP = 120
    TRIAL = 120
    RECONNECT = 60
    clock = staticmethod(time.monotonic)

    def __init__(self, mode):
        super().__init__(daemon=True)
        self.mode = mode                  # "auto", "2.4", "5"
        self.pinger = Pinger()
        self.status = {}
        self.ips = []
        self.lock = threading.Lock()
        self.last_switch = 0.0
        self.backoff = 600
        self.next_upgrade = 0.0
        self.trial = None                 # time a 5 GHz trial started
        self.weak_since = None
        self.strong_since = None
        self.events = deque(maxlen=20)
        self.unusable = set()             # bands that failed to start

    def log(self, text):
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self.events.append(line)
        print(f" [BAND] {line}")

    def band(self):
        return self.status.get("band", "")

    def refresh(self):
        st = hotspot()
        if st.get("ok"):
            with self.lock:
                self.status = st
                self.ips = client_ips(st)
        return st

    def switch(self, target, why):
        name = BANDS[target]
        if name not in (self.status.get("supported") or []) or name in self.unusable:
            return False
        self.log(f"switching hotspot to {target} GHz: {why}")
        st = hotspot(name)
        self.last_switch = self.clock()
        self.weak_since = self.strong_since = None
        for c in list(STATS.clients.values()):
            c.rounds.clear()          # old link numbers belong to the old band
        if st.get("ok"):
            with self.lock:
                self.status = st
                self.ips = client_ips(st)
            if st.get("failed"):
                self.unusable.add(name)
                self.log(f"hotspot would not start on {target} GHz ({st.get('msg')}); "
                         f"staying on {BAND_NAMES.get(st.get('band'), st.get('band'))} "
                         "for this session")
                if SSDP:
                    SSDP.rejoin()
                return False
            self.log(f"hotspot now {BAND_NAMES.get(st.get('band'), st.get('band'))}"
                     + (f" ({st['msg']})" if st.get("msg") else ""))
            if SSDP:
                SSDP.rejoin()
            return True
        self.log(f"switch failed: {st.get('error')}")
        return False

    def snapshot(self):
        with self.lock:
            st = dict(self.status)
        return {"mode": self.mode, "band": BAND_NAMES.get(st.get("band"), st.get("band")),
                "state": st.get("state"), "ssid": st.get("ssid"),
                "supported": [BAND_NAMES.get(b, b) for b in st.get("supported") or []
                              if b not in self.unusable],
                "events": list(self.events)}

    def run(self):
        st = self.refresh()
        if not st.get("ok"):
            print(f" [BAND] Hotspot band control off: {st.get('error', 'not available')}")
            return
        print(f" [BAND] Hotspot {st.get('state')}, band "
              f"{BAND_NAMES.get(st.get('band'), st.get('band'))}, mode {self.mode}")
        if self.mode in BANDS and st.get("band") != BANDS[self.mode]:
            self.switch(self.mode, "set by --band")
        if not self.pinger.ok:
            print(" [BAND] ICMP not available; link quality will not be measured.")
        last_status = self.clock()
        while True:
            time.sleep(self.PROBE_EVERY)
            now = self.clock()
            if now - last_status >= self.STATUS_EVERY:
                self.refresh()
                last_status = now
            with self.lock:
                ips = list(self.ips)
            if self.pinger.ok:
                for ip in ips:
                    STATS.client(ip).rounds.append(self.pinger.burst(ip))
            if self.mode == "auto" and self.status.get("state") == "On":
                try:
                    self.decide(ips, now)
                except Exception as e:  # never let a decision bug stop serving
                    self.log(f"decision error: {e}")

    def decide(self, ips, now):
        band = self.band()
        on_5 = band in ("FiveGigahertz", "SixGigahertz", "Auto")

        # A 5 GHz trial: did the phones come back, and are they happy?
        if self.trial is not None:
            age = now - self.trial
            if not ips and age >= self.RECONNECT:
                self.trial = None
                self.fail_upgrade(now, "no phone reconnected on 5 GHz")
                return
            if age >= self.TRIAL:
                self.trial = None
                self.backoff = 600
                self.log("5 GHz trial passed; staying on 5 GHz")

        if not ips:
            self.weak_since = self.strong_since = None
            return
        quals = [STATS.client(ip).quality() for ip in ips]
        if "unknown" in quals:
            return
        weak = "weak" in quals
        strong = all(q == "strong" for q in quals)
        self.weak_since = (self.weak_since or now) if weak else None
        self.strong_since = (self.strong_since or now) if strong else None

        if on_5 and weak:
            if self.trial is not None and now - self.trial >= 20:
                self.trial = None
                self.fail_upgrade(now, "phone weak on 5 GHz")
            elif now - self.weak_since >= self.WEAK_FOR and now - self.last_switch >= 30:
                self.switch("2.4", "weak link on 5 GHz (phone far away)")
                self.next_upgrade = now + self.backoff
            return

        if (not on_5 and strong and now - self.strong_since >= self.STRONG_FOR
                and now >= self.next_upgrade and now - self.last_switch >= self.MIN_GAP
                and STATS.idle_for() >= self.IDLE_FOR):
            if self.switch("5", "strong link and nothing playing (phone close)"):
                self.trial = now

    def fail_upgrade(self, now, why):
        self.switch("2.4", why)
        self.next_upgrade = now + self.backoff
        self.log(f"next 5 GHz try in {self.backoff // 60} min")
        self.backoff = min(self.backoff * 2, 7200)


BAND = None  # the running BandManager, if any


# --------------------------------------------------------------------------
# DLNA / UPnP MediaServer
# --------------------------------------------------------------------------

DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaServer:1"
CDS_TYPE = "urn:schemas-upnp-org:service:ContentDirectory:1"
CMS_TYPE = "urn:schemas-upnp-org:service:ConnectionManager:1"
SERVER_HDR = f"{sys.platform}/1.0 UPnP/1.0 HotspotMovieServer/{VERSION}"
DLNA_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"


def device_description():
    def service(stype, sid, path):
        return (f"<service><serviceType>{stype}</serviceType>"
                f"<serviceId>urn:upnp-org:serviceId:{sid}</serviceId>"
                f"<SCPDURL>/dlna/{path}.xml</SCPDURL>"
                f"<controlURL>/dlna/{path}/control</controlURL>"
                f"<eventSubURL>/dlna/{path}/event</eventSubURL></service>")
    return f"""<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
<specVersion><major>1</major><minor>0</minor></specVersion>
<device>
<deviceType>{DEVICE_TYPE}</deviceType>
<friendlyName>{xesc(CFG.name)}</friendlyName>
<manufacturer>Hotspot Movie Server</manufacturer>
<manufacturerURL>https://github.com/rasmis1235/hotspot-movie-server</manufacturerURL>
<modelDescription>Folder video streaming server</modelDescription>
<modelName>Hotspot Movie Server</modelName>
<modelNumber>{VERSION}</modelNumber>
<UDN>uuid:{CFG.udn}</UDN>
<dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>
<presentationURL>/</presentationURL>
<serviceList>
{service(CDS_TYPE, "ContentDirectory", "cds")}
{service(CMS_TYPE, "ConnectionManager", "cms")}
</serviceList>
</device>
</root>"""


def scpd(actions, variables):
    acts = "".join(
        f"<action><name>{name}</name><argumentList>" +
        "".join(f"<argument><name>{a}</name><direction>{d}</direction>"
                f"<relatedStateVariable>{v}</relatedStateVariable></argument>"
                for a, d, v in args) +
        "</argumentList></action>"
        for name, args in actions)
    svars = "".join(
        f'<stateVariable sendEvents="{"yes" if ev else "no"}"><name>{n}</name>'
        f"<dataType>{t}</dataType>" +
        ("<allowedValueList>" + "".join(f"<allowedValue>{x}</allowedValue>" for x in allowed) +
         "</allowedValueList>" if allowed else "") +
        "</stateVariable>"
        for n, t, ev, allowed in variables)
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<scpd xmlns="urn:schemas-upnp-org:service-1-0">'
            "<specVersion><major>1</major><minor>0</minor></specVersion>"
            f"<actionList>{acts}</actionList>"
            f"<serviceStateTable>{svars}</serviceStateTable></scpd>")


CDS_SCPD = scpd(
    [("Browse", [("ObjectID", "in", "A_ARG_TYPE_ObjectID"),
                 ("BrowseFlag", "in", "A_ARG_TYPE_BrowseFlag"),
                 ("Filter", "in", "A_ARG_TYPE_Filter"),
                 ("StartingIndex", "in", "A_ARG_TYPE_Index"),
                 ("RequestedCount", "in", "A_ARG_TYPE_Count"),
                 ("SortCriteria", "in", "A_ARG_TYPE_SortCriteria"),
                 ("Result", "out", "A_ARG_TYPE_Result"),
                 ("NumberReturned", "out", "A_ARG_TYPE_Count"),
                 ("TotalMatches", "out", "A_ARG_TYPE_Count"),
                 ("UpdateID", "out", "A_ARG_TYPE_UpdateID")]),
     ("GetSearchCapabilities", [("SearchCaps", "out", "SearchCapabilities")]),
     ("GetSortCapabilities", [("SortCaps", "out", "SortCapabilities")]),
     ("GetSystemUpdateID", [("Id", "out", "SystemUpdateID")])],
    [("A_ARG_TYPE_ObjectID", "string", False, None),
     ("A_ARG_TYPE_BrowseFlag", "string", False, ["BrowseMetadata", "BrowseDirectChildren"]),
     ("A_ARG_TYPE_Filter", "string", False, None),
     ("A_ARG_TYPE_Index", "ui4", False, None),
     ("A_ARG_TYPE_Count", "ui4", False, None),
     ("A_ARG_TYPE_SortCriteria", "string", False, None),
     ("A_ARG_TYPE_Result", "string", False, None),
     ("A_ARG_TYPE_UpdateID", "ui4", False, None),
     ("SearchCapabilities", "string", False, None),
     ("SortCapabilities", "string", False, None),
     ("SystemUpdateID", "ui4", True, None)])

CMS_SCPD = scpd(
    [("GetProtocolInfo", [("Source", "out", "SourceProtocolInfo"),
                          ("Sink", "out", "SinkProtocolInfo")]),
     ("GetCurrentConnectionIDs", [("ConnectionIDs", "out", "CurrentConnectionIDs")]),
     ("GetCurrentConnectionInfo", [("ConnectionID", "in", "A_ARG_TYPE_ConnectionID"),
                                   ("RcsID", "out", "A_ARG_TYPE_RcsID"),
                                   ("AVTransportID", "out", "A_ARG_TYPE_AVTransportID"),
                                   ("ProtocolInfo", "out", "A_ARG_TYPE_ProtocolInfo"),
                                   ("PeerConnectionManager", "out", "A_ARG_TYPE_ConnectionManager"),
                                   ("PeerConnectionID", "out", "A_ARG_TYPE_ConnectionID"),
                                   ("Direction", "out", "A_ARG_TYPE_Direction"),
                                   ("Status", "out", "A_ARG_TYPE_ConnectionStatus")])],
    [("SourceProtocolInfo", "string", True, None),
     ("SinkProtocolInfo", "string", True, None),
     ("CurrentConnectionIDs", "string", True, None),
     ("A_ARG_TYPE_ConnectionID", "i4", False, None),
     ("A_ARG_TYPE_RcsID", "i4", False, None),
     ("A_ARG_TYPE_AVTransportID", "i4", False, None),
     ("A_ARG_TYPE_ProtocolInfo", "string", False, None),
     ("A_ARG_TYPE_ConnectionManager", "string", False, None),
     ("A_ARG_TYPE_Direction", "string", False, ["Input", "Output"]),
     ("A_ARG_TYPE_ConnectionStatus", "string", False,
      ["OK", "ContentFormatMismatch", "InsufficientBandwidth", "UnreliableChannel", "Unknown"])])


# Object IDs: "0" = root, "d:<rel>" = folder, "f:<rel>" = video file.
def folder_id(rel):
    return "0" if not rel else "d:" + rel


def parent_id(rel):
    return folder_id(os.path.dirname(rel).replace("\\", "/"))


DIDL_OPEN = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
             'xmlns:dc="http://purl.org/dc/elements/1.1/" '
             'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
             'xmlns:sec="http://www.sec.co.kr/" '
             'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">')


def didl_container(rel, count):
    title = CFG.name if not rel else os.path.basename(rel)
    pid = "-1" if not rel else parent_id(rel)
    return (f'<container id={quoteattr(folder_id(rel))} parentID={quoteattr(pid)} '
            f'restricted="1" searchable="0" childCount="{count}">'
            f"<dc:title>{xesc(title)}</dc:title>"
            "<upnp:class>object.container.storageFolder</upnp:class></container>")


def didl_item(rel, size, base):
    url = f"{base}/v/{quote(rel)}"
    mime = mime_of(rel)
    out = (f'<item id={quoteattr("f:" + rel)} parentID={quoteattr(parent_id(rel))} restricted="1">'
           f"<dc:title>{xesc(nice_name(rel))}</dc:title>"
           "<upnp:class>object.item.videoItem</upnp:class>"
           f'<res protocolInfo="http-get:*:{mime}:{DLNA_FEATURES}" size="{size}">{xesc(url)}</res>')
    sub = subtitle_for(rel)
    if sub:
        sub_url = xesc(f"{base}/v/{quote(sub)}")
        ext = os.path.splitext(sub)[1][1:]
        out += (f'<res protocolInfo="http-get:*:{mime_of(sub)}:*">{sub_url}</res>'
                f'<sec:CaptionInfoEx sec:type="{ext}">{sub_url}</sec:CaptionInfoEx>')
    return out + "</item>"


def browse(object_id, flag, start, count, base):
    """Returns (didl_xml, number_returned, total_matches) or None if not found."""
    if object_id == "0":
        kind, rel = "d", ""
    elif object_id[:2] in ("d:", "f:"):
        kind, rel = object_id[0], object_id[2:]
    else:
        return None
    full = safe_path(rel) if rel else CFG.root
    if not full or not os.path.exists(full):
        return None

    if flag == "BrowseMetadata":
        if kind == "f":
            body = didl_item(rel, os.path.getsize(full), base)
        else:
            folders, files = list_dir(rel)
            body = didl_container(rel, len(folders) + len(files))
        return DIDL_OPEN + body + "</DIDL-Lite>", 1, 1

    folders, files = list_dir(rel)
    entries = [("d", f) for f in folders] + [("f", f) for f in files]
    total = len(entries)
    page = entries[start:start + count] if count > 0 else entries[start:]
    parts = []
    for k, e in page:
        if k == "d":
            sub_folders, sub_files = list_dir(e)
            parts.append(didl_container(e, len(sub_folders) + len(sub_files)))
        else:
            parts.append(didl_item(e[0], e[1], base))
    return DIDL_OPEN + "".join(parts) + "</DIDL-Lite>", len(page), total


def soap_envelope(inner):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f"<s:Body>{inner}</s:Body></s:Envelope>")


def soap_response(service, action, values):
    args = "".join(f"<{k}>{xesc(str(v))}</{k}>" for k, v in values)
    return soap_envelope(f'<u:{action}Response xmlns:u="{service}">{args}</u:{action}Response>')


def soap_fault(code, desc):
    return soap_envelope(
        "<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>"
        '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
        f"<errorCode>{code}</errorCode><errorDescription>{xesc(desc)}</errorDescription>"
        "</UPnPError></detail></s:Fault>")


def parse_soap(body):
    root = ET.fromstring(body)
    for el in root.iter():
        if el.tag.split("}")[-1] == "Body" and len(el):
            action = el[0]
            return (action.tag.split("}")[-1],
                    {c.tag.split("}")[-1]: (c.text or "") for c in action})
    raise ValueError("no SOAP body")


class SSDPServer(threading.Thread):
    """Announces the media server on the network (SSDP) and answers searches."""

    GROUP = "239.255.255.250"
    PORT = 1900

    def __init__(self):
        super().__init__(daemon=True)
        self.joined = set()
        self.sock = None
        self.types = ["upnp:rootdevice", f"uuid:{CFG.udn}", DEVICE_TYPE, CDS_TYPE, CMS_TYPE]

    def usn(self, nt):
        return nt if nt.startswith("uuid:") else f"uuid:{CFG.udn}::{nt}"

    def location(self, ip):
        return f"http://{ip}:{CFG.port}/dlna/description.xml"

    def join_groups(self):
        if not self.sock:
            return
        for ip in local_ips():
            if ip in self.joined:
                continue
            try:
                mreq = socket.inet_aton(self.GROUP) + socket.inet_aton(ip)
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                self.joined.add(ip)
            except OSError:
                pass

    def rejoin(self):
        """After the hotspot restarts its interface comes back fresh."""
        self.joined.clear()
        self.join_groups()
        self.notify()

    def notify(self, nts="ssdp:alive"):
        for ip in local_ips():
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                for nt in self.types:
                    msg = (f"NOTIFY * HTTP/1.1\r\nHOST: {self.GROUP}:{self.PORT}\r\n"
                           "CACHE-CONTROL: max-age=1800\r\n"
                           f"LOCATION: {self.location(ip)}\r\nNT: {nt}\r\nNTS: {nts}\r\n"
                           f"SERVER: {SERVER_HDR}\r\nUSN: {self.usn(nt)}\r\n\r\n")
                    s.sendto(msg.encode(), (self.GROUP, self.PORT))
                s.close()
            except OSError:
                pass

    def announcer(self):
        for _ in range(3):
            self.notify()
            time.sleep(1)
        while True:
            time.sleep(30)
            self.join_groups()  # pick up the hotspot if it was turned on later
            self.notify()

    def answer(self, data, addr):
        try:
            text = data.decode("utf-8", "replace")
        except Exception:
            return
        if not text.startswith("M-SEARCH"):
            return
        headers = {}
        for line in text.split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().upper()] = v.strip()
        if "ssdp:discover" not in headers.get("MAN", ""):
            return
        st = headers.get("ST", "")
        if st == "ssdp:all":
            targets = self.types
        elif st in self.types:
            targets = [st]
        else:
            return
        ip = ip_towards(addr[0])
        try:
            mx = min(int(headers.get("MX", "1")), 3)
        except ValueError:
            mx = 1
        time.sleep(random.uniform(0, max(mx, 1) * 0.3))
        for t in targets:
            msg = ("HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\n"
                   f"DATE: {formatdate(usegmt=True)}\r\nEXT:\r\n"
                   f"LOCATION: {self.location(ip)}\r\nSERVER: {SERVER_HDR}\r\n"
                   f"ST: {t}\r\nUSN: {self.usn(t)}\r\nContent-Length: 0\r\n\r\n")
            try:
                self.sock.sendto(msg.encode(), addr)
            except OSError:
                pass

    def run(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", self.PORT))
            self.sock = sock
            self.join_groups()
        except OSError as e:
            print(f" [DLNA] Could not listen on UDP 1900 ({e}); announcing only.")
        threading.Thread(target=self.announcer, daemon=True).start()
        if not self.sock:
            return
        while True:
            try:
                data, addr = self.sock.recvfrom(8192)
            except OSError:
                continue
            threading.Thread(target=self.answer, args=(data, addr), daemon=True).start()


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

def status_info():
    with STATS.lock:
        clients = {ip: c.summary() for ip, c in STATS.clients.items()}
    return {"version": VERSION,
            "hotspot": BAND.snapshot() if BAND else {"mode": "off"},
            "clients": clients}


def status_line():
    """One human line for the web page."""
    if not BAND:
        return ""
    snap = BAND.snapshot()
    parts = [f"Hotspot <b>{html.escape(str(snap.get('band')))}</b> "
             f"(band: {html.escape(snap['mode'])})"]
    for ip, c in status_info()["clients"].items():
        if c["rtt_ms"] is not None:
            parts.append(f"{html.escape(ip)}: link {c['quality']}, "
                         f"{c['rtt_ms']:g} ms, {c['loss_pct']:g}% loss")
    return " &middot; ".join(parts) + ' &middot; <a href="/status" style="color:#ffb74d">details</a>'


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # Phones drop connections all the time (seek, pause, screen off,
        # hotspot band switch). That is not an error worth a traceback.
        if isinstance(sys.exc_info()[1], QUIET_ERRORS):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"HotspotMovieServer/{VERSION}"
    timeout = IDLE_TIMEOUT

    def setup(self):
        super().setup()
        for level, opt, val in ((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
                                (socket.SOL_SOCKET, socket.SO_SNDBUF, SNDBUF),
                                (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)):
            try:
                self.connection.setsockopt(level, opt, val)
            except OSError:
                pass

    def log_message(self, fmt, *args):
        # Log page hits and new plays only, not every seek / DLNA call.
        if (self.command == "GET" and "Range" not in self.headers
                and not self.path.startswith("/dlna/")):
            sys.stdout.write(f"[{self.client_address[0]}] {unquote(self.path)[:90]}\n")

    def base_url(self):
        host = self.headers.get("Host") or f"{ip_towards(self.client_address[0])}:{CFG.port}"
        return f"http://{host}"

    def send_text(self, body, ctype, code=200, extra=None):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # --- routing ---------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path in ("/", "/index.html"):
            return self.send_text(self.index_page(), "text/html; charset=utf-8")
        if path in ("/playlist.m3u", "/playlist.m3u8"):
            return self.send_text(self.playlist(), "audio/x-mpegurl; charset=utf-8")
        if path == "/status":
            return self.send_text(json.dumps(status_info(), indent=2),
                                  "application/json; charset=utf-8",
                                  extra={"Cache-Control": "no-store"})
        if path.startswith("/v/"):
            return self.send_file(path[3:])
        if CFG.dlna:
            xml = 'text/xml; charset="utf-8"'
            if path == "/dlna/description.xml":
                return self.send_text(device_description(), xml)
            if path == "/dlna/cds.xml":
                return self.send_text(CDS_SCPD, xml)
            if path == "/dlna/cms.xml":
                return self.send_text(CMS_SCPD, xml)
        self.send_text("Not found", "text/plain", 404)

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if not CFG.dlna or path not in ("/dlna/cds/control", "/dlna/cms/control"):
            return self.send_text("Not found", "text/plain", 404)
        xml = 'text/xml; charset="utf-8"'
        try:
            action, args = parse_soap(body)
        except Exception:
            return self.send_text(soap_fault(402, "Invalid Args"), xml, 500)

        if path == "/dlna/cds/control":
            if action == "Browse":
                try:
                    start = int(args.get("StartingIndex") or 0)
                    count = int(args.get("RequestedCount") or 0)
                except ValueError:
                    return self.send_text(soap_fault(402, "Invalid Args"), xml, 500)
                res = browse(args.get("ObjectID", "0"), args.get("BrowseFlag", ""),
                             start, count, self.base_url())
                if res is None:
                    return self.send_text(soap_fault(701, "No such object"), xml, 500)
                didl, returned, total = res
                return self.send_text(soap_response(CDS_TYPE, "Browse", [
                    ("Result", didl), ("NumberReturned", returned),
                    ("TotalMatches", total), ("UpdateID", 1)]), xml)
            if action == "GetSearchCapabilities":
                return self.send_text(soap_response(CDS_TYPE, action, [("SearchCaps", "")]), xml)
            if action == "GetSortCapabilities":
                return self.send_text(soap_response(CDS_TYPE, action, [("SortCaps", "")]), xml)
            if action == "GetSystemUpdateID":
                return self.send_text(soap_response(CDS_TYPE, action, [("Id", 1)]), xml)
        else:
            if action == "GetProtocolInfo":
                src = ",".join(sorted({f"http-get:*:{mime_of('x' + e)}:*" for e in VIDEO_EXT}))
                return self.send_text(soap_response(CMS_TYPE, action,
                                                    [("Source", src), ("Sink", "")]), xml)
            if action == "GetCurrentConnectionIDs":
                return self.send_text(soap_response(CMS_TYPE, action, [("ConnectionIDs", "0")]), xml)
            if action == "GetCurrentConnectionInfo":
                return self.send_text(soap_response(CMS_TYPE, action, [
                    ("RcsID", -1), ("AVTransportID", -1), ("ProtocolInfo", ""),
                    ("PeerConnectionManager", ""), ("PeerConnectionID", -1),
                    ("Direction", "Output"), ("Status", "OK")]), xml)
        self.send_text(soap_fault(401, "Invalid Action"), xml, 500)

    def do_SUBSCRIBE(self):
        # Eventing is not needed by players; accept so clients don't complain.
        self.send_response(200)
        self.send_header("SID", f"uuid:{uuid.uuid4()}")
        self.send_header("TIMEOUT", "Second-1800")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_UNSUBSCRIBE(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # --- pages -----------------------------------------------------------

    def playlist(self):
        base = self.base_url()
        lines = ["#EXTM3U"]
        for rel, _ in list_videos():
            lines.append(f"#EXTINF:-1,{nice_name(rel)}")
            lines.append(f"{base}/v/{quote(rel)}")
        return "\n".join(lines) + "\n"

    def index_page(self):
        base = self.base_url()
        items = []
        for rel, size in list_videos():
            url = f"{base}/v/{quote(rel)}"
            name = html.escape(nice_name(rel))
            android = ("intent:" + url.replace("http://", "//", 1) +
                       "#Intent;package=org.videolan.vlc;type=video/*;scheme=http;end")
            ios = "vlc-x-callback://x-callback-url/stream?url=" + quote(url, safe="")
            items.append(f"""
      <li>
        <div class="name">{name}</div>
        <div class="meta">{html.escape(rel)} &middot; {nice_size(size)}</div>
        <div class="btns">
          <a class="b vlc" href="{html.escape(android)}">VLC (Android)</a>
          <a class="b vlc" href="{html.escape(ios)}">VLC (iPhone)</a>
          <a class="b" href="{html.escape(url)}">Play in browser</a>
          <button class="b" onclick="copy('{html.escape(url)}', this)">Copy link</button>
        </div>
      </li>""")
        body = "".join(items) or "<li>No movies found in the folder.</li>"
        dlna_tip = (f"<br>Or in VLC open <b>Local Network</b> and pick <b>{html.escape(CFG.name)}</b> "
                    "(no password needed)." if CFG.dlna else "")
        band = status_line()
        if band:
            dlna_tip += f"<br>{band}"
        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(CFG.name)}</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#111; color:#eee; margin:0; padding:16px; }}
  h1 {{ margin:0 0 4px; }}
  .tip {{ color:#aaa; font-size:14px; margin-bottom:16px; line-height:1.6; }}
  .tip code {{ background:#222; padding:2px 6px; border-radius:4px; color:#ffb74d; word-break:break-all; }}
  ul {{ list-style:none; padding:0; }}
  li {{ background:#1d1d1d; border-radius:10px; padding:14px; margin-bottom:12px; }}
  .name {{ font-size:18px; font-weight:600; }}
  .meta {{ color:#888; font-size:12px; margin:4px 0 10px; word-break:break-all; }}
  .btns {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .b {{ background:#333; color:#fff; border:0; padding:10px 14px; border-radius:8px;
        text-decoration:none; font-size:14px; cursor:pointer; }}
  .vlc {{ background:#e85d00; }}
</style></head><body>
<h1>{html.escape(CFG.name)}</h1>
<div class="tip">In <b>VLC</b> &rarr; Open Network Stream &rarr; <code>{html.escape(base)}/playlist.m3u</code>{dlna_tip}</div>
<ul>{body}</ul>
<script>
function copy(t, el) {{
  const done = () => {{ el.textContent = "Copied!"; setTimeout(() => el.textContent = "Copy link", 1500); }};
  if (navigator.clipboard && window.isSecureContext) {{ navigator.clipboard.writeText(t).then(done); return; }}
  const a = document.createElement("textarea"); a.value = t; document.body.appendChild(a);
  a.select(); document.execCommand("copy"); a.remove(); done();
}}
</script>
</body></html>"""

    # --- file streaming --------------------------------------------------

    def send_file(self, rel):
        full = safe_path(rel)
        hidden = any(not visible(p) for p in rel.replace("\\", "/").split("/") if p)
        if not full or hidden or not os.path.isfile(full):
            return self.send_text("Not found", "text/plain", 404)
        ext = os.path.splitext(full)[1].lower()
        if ext not in VIDEO_EXT and ext not in SUB_EXT:
            return self.send_text("Forbidden", "text/plain", 403)

        size = os.path.getsize(full)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                s, e = rng[6:].split(",")[0].strip().split("-")
                if s:
                    start = int(s)
                    end = int(e) if e else size - 1
                else:  # suffix range: last N bytes
                    start = max(0, size - int(e))
                end = min(end, size - 1)
                if start > end or start >= size:
                    raise ValueError
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)

        length = end - start + 1
        self.send_header("Content-Type", mime_of(full))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if ext in VIDEO_EXT:
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
        self.end_headers()
        if self.command == "HEAD":
            return
        self.stream(full, start, length)

    def stream(self, full, start, length):
        """Send a byte range with disk read-ahead and adaptive chunk size.

        A reader thread keeps a few chunks ready so the disk and the WiFi work
        at the same time. The chunk doubles while the phone swallows data
        quickly (fewer syscalls, full speed for 4K) and halves when sends
        start to block (the phone is far or its buffer is full), so a seek
        never waits behind megabytes of stale data.
        """
        stats = STATS.client(self.client_address[0])
        size = [stats.chunk]
        q = queue.Queue(maxsize=PREFETCH)
        stop = threading.Event()

        def put(item):
            while not stop.is_set():
                try:
                    q.put(item, timeout=0.5)
                    return
                except queue.Full:
                    pass

        def reader():
            try:
                with open(full, "rb", buffering=0) as f:
                    f.seek(start)
                    left = length
                    while left > 0 and not stop.is_set():
                        buf = f.read(min(size[0], left))
                        if not buf:
                            break
                        left -= len(buf)
                        put(buf)
            except OSError:
                pass
            finally:
                put(None)

        threading.Thread(target=reader, daemon=True).start()
        with stats.lock:
            stats.streams += 1
        sent = 0
        try:
            while True:
                buf = q.get()
                if buf is None:
                    break
                t0 = time.perf_counter()
                self.connection.sendall(buf)
                dt = time.perf_counter() - t0
                sent += len(buf)
                if dt < 0.03 and size[0] < CHUNK_MAX:
                    size[0] *= 2
                elif dt > 0.25 and size[0] > CHUNK_MIN:
                    size[0] //= 2
                stats.sent(len(buf), size[0])
        except QUIET_ERRORS:
            self.close_connection = True   # player seeked, paused or left
        finally:
            stop.set()
            with stats.lock:
                stats.streams -= 1
        if sent < length:
            self.close_connection = True   # short body: never reuse the socket


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass

    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Stream a folder of movies to phones/TVs on your network.")
    ap.add_argument("folder", nargs="?", default=here,
                    help="folder with your movies (default: the folder this script is in)")
    ap.add_argument("-p", "--port", type=int, default=8000, help="HTTP port (default 8000)")
    ap.add_argument("-n", "--name", default=None,
                    help='name shown in VLC Local Network (default "Movies on <computer>")')
    ap.add_argument("--no-dlna", action="store_true", help="turn off DLNA / Local Network discovery")
    ap.add_argument("--band", choices=["auto", "2.4", "5", "off"],
                    default="auto" if os.name == "nt" else "off",
                    help="Windows Mobile Hotspot WiFi band: auto = 5 GHz when the phone is "
                         "close, 2.4 GHz when it is far (default on Windows); 2.4 or 5 = fixed; "
                         "off = leave the hotspot alone")
    args = ap.parse_args()

    CFG.root = os.path.realpath(os.path.expanduser(args.folder.strip('"')))
    if not os.path.isdir(CFG.root):
        sys.exit(f"Folder not found: {CFG.root}")
    CFG.port = args.port
    host = socket.gethostname()
    CFG.name = args.name or f"Movies on {host}"
    CFG.udn = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hotspot-movie-server:{host}:{CFG.root}"))
    CFG.dlna = not args.no_dlna
    CFG.band = args.band

    if os.name == "nt":
        Server.allow_reuse_address = False  # fail loudly if the port is taken
    try:
        server = Server(("0.0.0.0", CFG.port), Handler)
    except OSError as e:
        sys.exit(f"Cannot use port {CFG.port}: {e}\nIs the server already running? Try --port 8080")

    global SSDP, BAND
    ssdp = None
    if CFG.dlna:
        ssdp = SSDP = SSDPServer()
        ssdp.start()
    if CFG.band != "off":
        BAND = BandManager(CFG.band)
        BAND.start()

    videos = list_videos()
    print("=" * 62)
    print(f" Hotspot Movie Server {VERSION} - {len(videos)} movie(s) found")
    print(f" Folder: {CFG.root}")
    print("=" * 62)
    ips = local_ips()
    hotspot = [ip for ip in ips if ip.startswith("192.168.137.")]
    main_ip = hotspot[0] if hotspot else (ips[0] if ips else None)
    if hotspot:
        print("\n HOTSPOT ADDRESS (use this on phones):")
    elif main_ip:
        print("\n ADDRESS (use this on phones on the same WiFi):")
    if main_ip:
        print(f"   Web page : http://{main_ip}:{CFG.port}/")
        print(f"   VLC      : http://{main_ip}:{CFG.port}/playlist.m3u")
    if not hotspot and os.name == "nt":
        print("   (Windows hotspot not detected - its address is usually 192.168.137.1)")
    if CFG.dlna:
        print(f"   DLNA     : VLC > Local Network > \"{CFG.name}\"")
    if main_ip:
        print(f"   Status   : http://{main_ip}:{CFG.port}/status")
    others = [ip for ip in ips if ip != main_ip]
    if others:
        print("\n Other addresses on this computer:")
        for ip in others:
            print(f"   http://{ip}:{CFG.port}/")
    print("\n Close this window or press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping...")
        if ssdp:
            ssdp.notify("ssdp:byebye")


if __name__ == "__main__":
    main()
