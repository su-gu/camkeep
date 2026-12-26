#!/usr/bin/env python3
"""Camera Recorder - view, move and record one Wi-Fi camera on this computer.

Setup (once):   python -m pip install imageio-ffmpeg
Run:            python camera_recorder.py
Then use the page that opens at http://127.0.0.1:8765
Stop:           press Ctrl+C in this window
"""
import base64
import ctypes
import hashlib
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

PORT = 8765
FOLDER = Path(os.environ.get("CAMERA_RECORDER_FOLDER") or Path.home() / "CameraRecordings")
CONFIG = FOLDER / "settings.json"
LIVE = FOLDER / "live.jpg"
CLIP = re.compile(r"cam_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.mp4")
CLIP_SECONDS = 600       # one file every 10 minutes
STALL_SECONDS = 25       # restart if no video arrives for this long
MIN_FREE_GB = 3          # never fill the disk completely
DEFAULTS = {"ip": "", "user": "admin", "password": "", "address": "",
            "codec": "", "sub": "", "onvif": None, "keep_gb": 100, "recording": False}

# Addresses used by various CP Plus cameras, tried in this order.
CANDIDATES = [
    ":5543/live/channel0", ":5543/live/channel1",
    ":554/live/channel0", ":554/live/channel1",
    ":554/cam/realmonitor?channel=1&subtype=0",
    ":554/video/live?channel=1&subtype=0",
    ":8554/Streaming/Channels/101", ":554/Streaming/Channels/101",
    ":8554/live/channel0", ":8554/live/channel1", ":8554/stream1", ":554/stream1",
    ":8554/main", ":554/main", ":8554/", ":554/",
]
ONVIF_PORTS = [8000, 80, 8899, 2020, 8080, 8081, 5000, 10080, 6688]
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}


def find_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        sys.exit("One more step is needed. Run this, then start again:\n\n"
                 f"  \"{sys.executable}\" -m pip install imageio-ffmpeg\n")


def camera_url(cfg, address):
    login = f"{quote(cfg['user'], safe='')}:{quote(cfg['password'], safe='')}@"
    return f"rtsp://{login}{cfg['ip']}{address}"


def hide_password(text):
    return re.sub(r"(rtsp://)[^@\s]+@", r"\1***@", text)


def port_open(ip, port):
    try:
        with socket.create_connection((ip, port), 2):
            return True
    except OSError:
        return False


def probe(cfg, address):
    """Return (codec, size, error) for one camera address."""
    try:
        done = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostdin", "-rtsp_transport", "tcp",
             "-timeout", "8000000", "-i", camera_url(cfg, address)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=25, **NO_WINDOW)
    except subprocess.TimeoutExpired:
        return None, None, "no reply in time"
    text = done.stderr.decode("utf-8", "replace")
    match = re.search(r"Video: (\w+).*?(\d{3,5}x\d{3,5})", text)
    if match:
        return match[1], match[2], None
    if "401" in text or "403" in text:
        return None, None, "login"
    last = (text.strip().splitlines() or ["no details"])[-1]
    return None, None, hide_password(last)[-120:]


class LoginRefused(Exception):
    pass


def soap(cfg, port, path, body, offset=None):
    """Send one Onvif request. offset=None sends it without a login."""
    security = ""
    if offset is not None:
        nonce = os.urandom(16)
        created = datetime.fromtimestamp(time.time() + offset, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        digest = hashlib.sha1(nonce + created.encode() + cfg["password"].encode()).digest()
        base = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
        security = (
            f'<s:Header><Security s:mustUnderstand="1" xmlns="{base}wssecurity-secext-1.0.xsd">'
            f'<UsernameToken><Username>{html.escape(cfg["user"])}</Username>'
            f'<Password Type="{base}username-token-profile-1.0#PasswordDigest">'
            f'{base64.b64encode(digest).decode()}</Password><Nonce EncodingType='
            f'"{base}soap-message-security-1.0#Base64Binary">{base64.b64encode(nonce).decode()}'
            f'</Nonce><Created xmlns="{base}wssecurity-utility-1.0.xsd">{created}</Created>'
            '</UsernameToken></Security></s:Header>')
    message = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
               f'{security}<s:Body>{body}</s:Body></s:Envelope>')
    url = f"http://{cfg['ip']}:{port}{path}"
    handlers = [urllib.request.ProxyHandler({})]
    if offset is not None:
        logins = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        logins.add_password(None, url, cfg["user"], cfg["password"])
        handlers.append(urllib.request.HTTPDigestAuthHandler(logins))
    request = urllib.request.Request(url, message.encode(), {
        "Content-Type": "application/soap+xml; charset=utf-8"})
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=6) as reply:
            text = reply.read(1_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        text = error.read(1_000_000).decode("utf-8", "replace")
        if error.code in (401, 403):
            raise LoginRefused from None
    if re.search(r"NotAuthorized|FailedAuthentication|not authorized", text, re.I):
        raise LoginRefused
    return text


def clock_offset(text):
    """Logins are time-stamped, so allow for the camera's clock being wrong."""
    utc = re.search(r"UTCDateTime>(.*?)</[^>]*UTCDateTime>", text, re.S)
    if not utc:
        return 0
    n = [re.search(rf"<[^>/]*\b{k}>\s*(\d+)", utc[1]) for k in
         ("Year", "Month", "Day", "Hour", "Minute", "Second")]
    try:
        return datetime(*(int(v[1]) for v in n), tzinfo=timezone.utc).timestamp() - time.time()
    except (TypeError, ValueError):
        return 0


def ask_onvif(cfg, port):
    """Ask the camera for its video addresses and how to move it."""
    device = "/onvif/device_service"
    dev, med = "http://www.onvif.org/ver10/device/wsdl", "http://www.onvif.org/ver10/media/wsdl"
    text = soap(cfg, port, device, f'<GetSystemDateAndTime xmlns="{dev}"/>')
    if "Envelope" not in text:
        return [], None
    offset = clock_offset(text)
    text = soap(cfg, port, device, f'<GetCapabilities xmlns="{dev}"><Category>All</Category>'
                                   '</GetCapabilities>', offset)
    def service(name):
        # Only the path is used, so the login never goes to any other address.
        match = re.search(rf"\b{name}>\s*<[^>]*XAddr>\s*https?://[^/<]+(/[^<\s]*)", text)
        return html.unescape(match[1]) if match else None
    media, ptz = service("Media") or "/onvif/media_service", service("PTZ")
    text = soap(cfg, port, media, f'<GetProfiles xmlns="{med}"/>', offset)
    found = []
    tokens = re.findall(r"<[^>]*\bProfiles\b[^>]*\btoken=\"([^\"]+)\"", text)[:4]
    move = {"port": port, "path": ptz, "token": tokens[0]} if ptz and tokens else None
    for token in tokens:
        text = soap(cfg, port, media,
                    f'<GetStreamUri xmlns="{med}"><StreamSetup>'
                    '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                    '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol>'
                    f'</Transport></StreamSetup><ProfileToken>{token}</ProfileToken></GetStreamUri>',
                    offset)
        uri = re.search(r"Uri>\s*(rtsp://[^<\s]+)", text)
        if uri:
            parts = urlsplit(html.unescape(uri[1]))
            address = f":{parts.port or 554}{parts.path}" + (f"?{parts.query}" if parts.query else "")
            if address not in found:
                found.append(address)
    return found, move


class Mover:
    """Pan and tilt. The camera is always told to stop, even if the page goes away."""

    def __init__(self):
        self.lock = threading.Lock()
        self.direction = None
        self.deadline = 0
        self.offset = None
        self.error = ""

    def send(self, body):
        cfg = REC.cfg
        move = cfg["onvif"]
        if self.offset is None:
            self.offset = clock_offset(soap(
                cfg, move["port"], "/onvif/device_service",
                '<GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/>'))
        text = soap(cfg, move["port"], move["path"], body.format(
            ns='xmlns="http://www.onvif.org/ver20/ptz/wsdl"',
            token=f'<ProfileToken>{move["token"]}</ProfileToken>'), self.offset)
        if re.search(r"<[^>]*\bFault\b", text):
            reason = re.search(r"Text[^>]*>([^<]+)<", text)
            raise ValueError(reason[1].strip() if reason else "the camera refused")

    def go(self, x, y):
        with self.lock:
            self.deadline = time.time() + 2.5
            if (x, y) == self.direction:
                return  # still held down
            vector = (f'<PanTilt x="{x * 0.6:.1f}" y="{y * 0.6:.1f}" '
                      'xmlns="http://www.onvif.org/ver10/schema"/>')
            try:
                self.send("<ContinuousMove {ns}>{token}<Velocity>" + vector +
                          "</Velocity></ContinuousMove>")
            except ValueError:  # some cameras only move in steps
                step = vector.replace("0.6", "0.1")
                self.send("<RelativeMove {ns}>{token}<Translation>" + step +
                          "</Translation></RelativeMove>")
            moving, self.direction = self.direction is not None, (x, y)
            if not moving:
                threading.Thread(target=self.guard, daemon=True).start()

    def stop(self):
        with self.lock:
            if self.direction is None:
                return
            for attempt in range(3):
                try:
                    self.send("<Stop {ns}>{token}<PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>")
                    break
                except (OSError, LoginRefused):
                    time.sleep(0.3)
                except ValueError:
                    break
            self.direction = None

    def guard(self):
        while self.direction is not None:
            if time.time() > self.deadline:
                self.stop()
                return
            time.sleep(0.2)


class LiveView:
    """One shared video feed for all open pages; it runs only while someone is watching."""

    def __init__(self):
        self.cond = threading.Condition()
        self.viewers = 0
        self.running = False
        self.frame = b""
        self.count = 0
        self.last = 0

    def join(self):
        with self.cond:
            self.viewers += 1
            if not self.running:
                self.running = True
                threading.Thread(target=self.loop, daemon=True).start()

    def leave(self):
        with self.cond:
            self.viewers -= 1

    def loop(self):
        idle = 0
        while True:
            with self.cond:
                if self.viewers < 1 and idle > 3:
                    self.running = False
                    return
            if self.viewers < 1:
                idle += 1
                time.sleep(0.5)
                continue
            idle = 0
            self.play()
            time.sleep(1)

    def play(self):
        cfg = dict(REC.cfg)
        proc = subprocess.Popen(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-rtsp_transport", "tcp", "-timeout", "6000000",
             "-fflags", "nobuffer", "-flags", "low_delay",
             "-i", camera_url(cfg, cfg["sub"] or cfg["address"]),
             "-an", "-vf", "fps=12,scale=w='min(960,iw)':h=-2", "-q:v", "5",
             "-f", "mjpeg", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            **NO_WINDOW)
        try:
            buffer, empty_since = b"", None
            while True:
                chunk = proc.stdout.read1(1 << 16)
                if not chunk:
                    return
                buffer += chunk
                while True:
                    end = buffer.find(b"\xff\xd9")
                    if end < 0:
                        break
                    frame, buffer = buffer[:end + 2], buffer[end + 2:]
                    with self.cond:
                        self.frame, self.last = frame, time.time()
                        self.count += 1
                        self.cond.notify_all()
                if len(buffer) > 5_000_000:
                    return
                if self.viewers > 0:
                    empty_since = None
                else:
                    empty_since = empty_since or time.time()
                    if time.time() - empty_since > 3:
                        return
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()


def find_camera(cfg):
    notes = []
    login_refused = False
    for port in ONVIF_PORTS:
        if not port_open(cfg["ip"], port):
            continue
        try:
            addresses, move = ask_onvif(cfg, port)
        except LoginRefused:
            login_refused = True
            notes.append(f"Onvif {port}: login refused")
            continue
        except (OSError, ValueError, urllib.error.URLError) as error:
            notes.append(f"Onvif {port}: {type(error).__name__}")
            continue
        notes.append(f"Onvif {port}: {', '.join(addresses) or 'no video address'}")
        working = []
        for address in addresses:
            codec, size, error = probe(cfg, address)
            if codec:
                width, height = map(int, size.split("x"))
                working.append((width * height, address, codec, size))
            else:
                login_refused |= error == "login"
                notes.append(f"{address}: {error}")
        if working:
            best = max(working)  # record the sharpest picture, watch the lightest
            sub = min(working)[1]
            return {"address": best[1], "codec": best[2], "size": best[3], "onvif": move,
                    "sub": sub if sub != best[1] else ""}, None

    ports = {int(re.match(r":(\d+)", c)[1]) for c in CANDIDATES}
    open_ports = {p for p in ports if port_open(cfg["ip"], p)}
    notes.append("Video ports open: " + (", ".join(map(str, sorted(open_ports))) or "none"))
    for address in CANDIDATES:
        if int(re.match(r":(\d+)", address)[1]) not in open_ports:
            continue
        codec, size, error = probe(cfg, address)
        if codec:
            return {"address": address, "codec": codec, "size": size,
                    "onvif": None, "sub": ""}, None
        login_refused |= error == "login"
        notes.append(f"{address}: {error}")
    if login_refused:
        problem = ("The camera answered but refused the login. Use the password you set "
                   "on the Onvif screen in ezyKam+, not your app password.")
    elif open_ports:
        problem = "The camera answered, but none of the known video addresses worked."
    else:
        problem = ("The camera isn't offering video on this network. Check that the IP "
                   "address is right and that Onvif is on in ezyKam+. If both are, this "
                   "camera probably doesn't allow laptop recording.")
    return None, problem + "\n\nDetails:\n" + "\n".join(notes)


class Recorder:
    def __init__(self):
        self.lock = threading.RLock()
        self.cfg = dict(DEFAULTS)
        try:
            self.cfg.update(json.loads(CONFIG.read_text("utf-8")))
        except (OSError, ValueError):
            pass
        self.proc = None
        self.status = "Stopped"
        self.quit = False
        self.wake = threading.Event()

    def save(self, **changes):
        with self.lock:
            self.cfg.update(changes)
            tmp = CONFIG.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cfg, indent=1), "utf-8")
            if os.name != "nt":
                tmp.chmod(0o600)
            tmp.replace(CONFIG)

    def command(self):
        cfg = self.cfg
        tag = ["-tag:v", "hvc1"] if cfg["codec"] == "hevc" else []
        return [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-rtsp_transport", "tcp", "-timeout", "6000000", "-fflags", "+genpts",
            "-skip_frame", "nokey",  # affects only the preview; recording is an exact copy
            "-i", camera_url(cfg, cfg["address"]),
            "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", *tag, "-c:a", "aac",
            "-f", "segment", "-segment_time", str(CLIP_SECONDS), "-reset_timestamps", "1",
            "-segment_format", "mp4",
            "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
            "-strftime", "1", "cam_%Y-%m-%d_%H-%M-%S.mp4",
            "-map", "0:v:0", "-an", "-vf", "scale=960:-2", "-fps_mode", "passthrough",
            "-q:v", "5", "-f", "image2", "-update", "1", "-atomic_writing", "1", "live.jpg",
        ]

    def stop_process(self):
        with self.lock:
            proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            try:
                proc.stdin.write(b"q")
                proc.stdin.flush()
                proc.wait(5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()

    def loop(self):
        if self.cfg["address"] and not self.cfg["onvif"]:
            # Settings from an older version: look up the live view and movement details.
            self.status = "Checking the camera"
            found, _ = find_camera(self.cfg)
            if found:
                found.pop("size")
                self.save(**found)
        while not self.quit:
            if not self.cfg["recording"]:
                self.status = "Stopped"
                self.wake.wait(1)
                self.wake.clear()
                continue
            if not tidy(self.cfg["keep_gb"]):
                self.status = "Paused: the laptop's disk is almost full"
                time.sleep(10)
                continue
            self.status = "Connecting"
            started = time.time()
            errors = deque(maxlen=20)
            proc = subprocess.Popen(self.command(), cwd=FOLDER, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    **NO_WINDOW)
            with self.lock:
                self.proc = proc
            threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True).start()
            last_size, last_growth, last_tidy = None, time.time(), time.time()
            while proc.poll() is None and self.cfg["recording"] and not self.quit:
                time.sleep(1)
                now = time.time()
                newest = max(clips(), default=None)
                # Clips are written in blocks, so new preview pictures count as progress too.
                size = (newest.name, newest.stat().st_size,
                        LIVE.stat().st_mtime if LIVE.exists() else 0) if newest else None
                if size != last_size:
                    if last_size is not None or (newest and newest.stat().st_mtime >= started):
                        self.status = "Recording"
                    last_size, last_growth = size, now
                elif now - last_growth > STALL_SECONDS:
                    self.status = "No video arriving, reconnecting"
                    break
                if now - last_tidy > 60:
                    last_tidy = now
                    if not tidy(self.cfg["keep_gb"]):
                        break
            self.stop_process()
            if self.cfg["recording"] and not self.quit:
                if errors:
                    print(hide_password(errors[-1].decode("utf-8", "replace").strip()))
                self.status = "Camera disconnected, trying again"
                # Reconnect at once after a dropout, but don't hammer a camera that is off.
                self.wake.wait(1 if time.time() - started > 20 else 5)
                self.wake.clear()


def clips():
    return [p for p in FOLDER.iterdir() if CLIP.fullmatch(p.name)]


def tidy(keep_gb):
    """Delete this program's oldest clips. Returns False if the disk is still too full."""
    files = sorted(clips())
    sizes = {p: p.stat().st_size for p in files}
    total = sum(sizes.values())
    free = shutil.disk_usage(FOLDER).free
    for old in files[:-1]:  # never the newest, which may be recording now
        if total <= keep_gb * 1e9 and free >= MIN_FREE_GB * 1e9:
            break
        try:
            old.unlink()
            total -= sizes[old]
            free += sizes[old]
        except OSError:
            pass  # being watched right now; try again next time
    return free >= MIN_FREE_GB * 1e9


def keep_awake():
    if os.name == "nt":
        # Must be repeated from a living thread for the setting to stay in force.
        def hold():
            while True:
                ctypes.windll.kernel32.SetThreadExecutionState(
                    0x80000001 if REC.cfg["recording"] else 0x80000000)
                time.sleep(30)
        threading.Thread(target=hold, daemon=True).start()
    elif sys.platform == "darwin":
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Camera Recorder</title>
<style>
:root{color-scheme:light dark;--bg:#f3f5f4;--card:#fff;--ink:#17211d;--dim:#5b6963;--line:#d5ddd9;--go:#0b6b4f;--stop:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#111614;--card:#1a211e;--ink:#e8eeeb;--dim:#9daca5;--line:#303a36;--go:#1b8a68;--stop:#c9433a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:auto;padding:20px;display:grid;gap:20px;grid-template-columns:minmax(0,1.8fr) minmax(280px,1fr)}
@media(max-width:800px){main{grid-template-columns:minmax(0,1fr)}}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:0 0 12px}
header{grid-column:1/-1;display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}
#view{background:#000;border-radius:6px;aspect-ratio:16/9;width:100%;display:grid;place-items:center;color:#bbb;overflow:hidden}
#view img,#view video{width:100%;height:100%;object-fit:contain}
label{display:block;margin-bottom:12px;color:var(--dim);font-size:14px}
input{display:block;width:100%;margin-top:4px;padding:9px;font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px}
button{font:inherit;padding:9px 16px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--ink);cursor:pointer}
button.main{background:var(--go);border-color:var(--go);color:#fff}button.stop{background:var(--stop);border-color:var(--stop);color:#fff}
button:disabled{opacity:.5;cursor:default}:focus-visible{outline:3px solid #4a9eda;outline-offset:2px}
#msg{white-space:pre-line;overflow-wrap:anywhere;margin:12px 0 0;font-size:15px}.dim{color:var(--dim);font-size:14px}
ul{list-style:none;padding:0;margin:0;max-height:340px;overflow:auto}
li button{width:100%;display:flex;justify-content:space-between;border:0;border-bottom:1px solid var(--line);border-radius:0;background:none;padding:10px 4px;font-variant-numeric:tabular-nums}
#pad{display:grid;grid-template-columns:repeat(3,52px);grid-auto-rows:44px;gap:6px;justify-content:center;margin-top:14px;touch-action:none}
#pad button{padding:0;font-size:18px;user-select:none;-webkit-user-select:none}#pad button.on{background:var(--go);color:#fff}
[hidden]{display:none!important}
</style><main>
<header><div><h1>Camera Recorder</h1><div id="status" role="status" class="dim">Loading</div></div>
<button id="toggle" class="main" disabled>Start recording</button></header>
<section><div id="view">Connect your camera to begin</div>
<div id="pad" role="group" aria-label="Move the camera" hidden>
<button style="grid-area:1/2" data-x="0" data-y="1" aria-label="Up">&#9650;</button>
<button style="grid-area:2/1" data-x="-1" data-y="0" aria-label="Left">&#9664;</button>
<button style="grid-area:2/3" data-x="1" data-y="0" aria-label="Right">&#9654;</button>
<button style="grid-area:3/2" data-x="0" data-y="-1" aria-label="Down">&#9660;</button></div>
<p class="dim" id="movemsg" role="status"></p>
<p class="dim" id="note"></p>
<button id="back" hidden>Back to live view</button></section>
<div style="display:grid;gap:20px;align-content:start">
<section><h2>Camera</h2><form id="form">
<label>Camera IP address<input id="ip" placeholder="192.168.1.20" required></label>
<label>Username<input id="user" required></label>
<label>Onvif password<input id="password" type="password" autocomplete="off"></label>
<label>Space to use (GB)<input id="keep_gb" type="number" min="5" max="20000" required></label>
<button class="main" id="connect">Find camera</button></form><p id="msg" role="alert"></p></section>
<section><h2>Recordings</h2><ul id="clips"></ul><p class="dim" id="folder"></p></section></div></main>
<script>
const $=id=>document.getElementById(id);let watching=false,filled=false,shown='';
const post=(u,b)=>fetch(u,{method:'POST',headers:{'X-Camera':'1'},body:JSON.stringify(b||{})}).then(r=>r.json());
let bad=0,snapUntil=0;
function live(s){$('pad').hidden=watching||!s.can_move;if(watching)return;
 if(!s.ready){$('view').textContent='Connect your camera to begin';return}
 if(document.hidden){$('view').replaceChildren();return}
 const now=Date.now(),snap=now<snapUntil;let i=$('view').querySelector('img');
 if(!i||i.dataset.snap!=(snap?1:0)){if(snap&&!s.live){$('view').textContent='Waiting for the camera';return}
  i=new Image;i.alt='Live camera view';i.dataset.snap=snap?1:0;bad=0;if(!snap)i.src='/live.mjpg?'+now;$('view').replaceChildren(i)}
 if(snap){if(s.live&&i.dataset.t!=s.live){i.dataset.t=s.live;i.src='/live.jpg?'+s.live}}
 else{bad=s.streaming?0:bad+1;if(bad>8){snapUntil=now+30000;bad=0}}
 $('note').textContent=snap?'Live video is unavailable right now, so this shows a new picture every few seconds.':s.can_move?'Hold a button, or an arrow key, to move the camera.':''}
document.addEventListener('visibilitychange',()=>{halt();tick()});
let held=null,beat=0,queue=Promise.resolve();
const send=(x,y)=>queue=queue.then(()=>post('/move',{x,y})).then(r=>{$('movemsg').textContent=r.message}).catch(()=>{$('movemsg').textContent='The program is not running'});
function start(b){if(held===b)return;halt();held=b;b.classList.add('on');const go=()=>send(+b.dataset.x,+b.dataset.y);go();beat=setInterval(go,1000)}
function halt(){if(!held)return;held.classList.remove('on');held=null;clearInterval(beat);send(0,0)}
for(const b of document.querySelectorAll('#pad button')){b.onpointerdown=e=>{e.preventDefault();b.setPointerCapture(e.pointerId);start(b)};b.onpointerup=b.onpointercancel=b.onlostpointercapture=halt;b.oncontextmenu=e=>e.preventDefault()}
const keys={ArrowUp:'Up',ArrowDown:'Down',ArrowLeft:'Left',ArrowRight:'Right'};
addEventListener('keydown',e=>{const a=e.target;if(a.matches('input,video')||$('pad').hidden)return;
 let b=keys[e.key]&&document.querySelector(`#pad [aria-label=${keys[e.key]}]`);if(!b&&(e.key==' '||e.key=='Enter')&&a.closest('#pad'))b=a;if(b){e.preventDefault();if(!e.repeat)start(b)}});
addEventListener('keyup',halt);addEventListener('blur',halt);
function play(n){halt();watching=true;$('pad').hidden=true;const v=document.createElement('video');v.controls=v.autoplay=true;v.src='/clip/'+n;
 v.onerror=()=>{$('note').textContent="This browser can't play this clip. Open it from the recordings folder with VLC."};
 $('view').replaceChildren(v);$('back').hidden=false;$('note').textContent=n}
$('back').onclick=()=>{watching=false;$('back').hidden=true;$('view').replaceChildren();tick()};
async function tick(){let s;try{s=await(await fetch('/state')).json()}catch{$('status').textContent='The program is not running';return}
 $('status').textContent=s.status;const t=$('toggle');t.disabled=!s.ready;t.textContent=s.recording?'Stop recording':'Start recording';t.className=s.recording?'stop':'main';t.dataset.on=s.recording?1:'';
 if(!filled){filled=true;for(const k of['ip','user','keep_gb'])$(k).value=s[k];if(s.has_password)$('password').placeholder='Saved'}
 $('folder').textContent=`${s.used_gb} GB used in ${s.folder}`;live(s);
 const key=JSON.stringify(s.clips);if(key!=shown){shown=key;$('clips').replaceChildren(...s.clips.map(c=>{const l=document.createElement('li'),b=document.createElement('button');
 for(const x of[c.label,c.mb+' MB']){const e=document.createElement('span');e.textContent=x;b.append(e)}b.onclick=()=>play(c.name);l.append(b);return l}));if(!s.clips.length)$('clips').textContent='No recordings yet'}}
$('toggle').onclick=async()=>{await post('/record',{on:!$('toggle').dataset.on});tick()};
$('form').onsubmit=async e=>{e.preventDefault();$('connect').disabled=true;$('msg').textContent='Looking for the camera. This can take a minute.';
 try{const r=await post('/connect',{ip:$('ip').value.trim(),user:$('user').value.trim(),password:$('password').value,keep_gb:+$('keep_gb').value});$('msg').textContent=r.message}
 catch{$('msg').textContent='Something went wrong. Check that the program is still running.'}$('connect').disabled=false;tick()};
tick();setInterval(tick,2000)</script></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", code=200):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        # Blocks other websites from reaching this page through the browser.
        if self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return True
        self.close_connection = True
        self.reply({"message": "Not allowed"}, code=403)
        return False

    def do_GET(self):
        if not self.allowed():
            return
        path = unquote(urlsplit(self.path).path)
        try:
            if path == "/":
                self.reply(PAGE, "text/html; charset=utf-8")
            elif path == "/state":
                self.reply(self.state())
            elif path == "/live.jpg" and LIVE.exists():
                self.reply(LIVE.read_bytes(), "image/jpeg")
            elif path == "/live.mjpg" and REC.cfg["address"]:
                self.stream()
            elif path.startswith("/clip/") and CLIP.fullmatch(path[6:]) and (FOLDER / path[6:]).exists():
                self.send_clip(FOLDER / path[6:])
            else:
                self.reply({"message": "Not found"}, code=404)
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True

    def state(self):
        cfg = REC.cfg
        files = sorted(clips(), reverse=True)
        sizes = [p.stat().st_size for p in files]
        fresh = cfg["recording"] and LIVE.exists() and time.time() - LIVE.stat().st_mtime < 60
        return {
            "status": REC.status, "recording": cfg["recording"], "ready": bool(cfg["address"]),
            "ip": cfg["ip"], "user": cfg["user"], "keep_gb": cfg["keep_gb"],
            "has_password": bool(cfg["password"]), "folder": str(FOLDER),
            "used_gb": round(sum(sizes) / 1e9, 1),
            "can_move": bool(cfg["onvif"]), "streaming": time.time() - VIEW.last < 5,
            "live": LIVE.stat().st_mtime_ns // 1_000_000 if fresh else 0,
            "clips": [{"name": p.name, "mb": round(s / 1e6),
                       "label": p.name[4:14] + "  " + p.name[15:23].replace("-", ":")}
                      for p, s in zip(files[:300], sizes)],
        }

    def stream(self):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.connection.settimeout(15)
        VIEW.join()
        try:
            seen = VIEW.count
            while True:
                with VIEW.cond:
                    if not VIEW.cond.wait_for(lambda: VIEW.count != seen, 20):
                        return
                    seen, frame = VIEW.count, VIEW.frame
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
        except OSError:
            pass  # the page was closed
        finally:
            VIEW.leave()

    def send_clip(self, path):
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if match and (match[1] or match[2]):
            code = 206
            if match[1]:
                start = int(match[1])
                end = min(int(match[2] or end), end)
            else:
                start = max(size - int(match[2]), 0)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        left = end - start + 1
        with path.open("rb") as file:
            file.seek(start)
            while left > 0:
                chunk = file.read(min(left, 1 << 18))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get("X-Camera") != "1":
            self.close_connection = True
            return self.reply({"message": "Not allowed"}, code=403)
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/record":
                REC.save(recording=bool(data["on"]) and bool(REC.cfg["address"]))
                REC.wake.set()
                self.reply({"message": "ok"})
            elif self.path == "/move":
                self.reply({"message": self.move(data)})
            elif self.path == "/connect":
                self.reply({"message": self.connect(data)})
            else:
                self.reply({"message": "Not found"}, code=404)
        except (KeyError, ValueError, TypeError):
            self.reply({"message": "Please check the values you entered."}, code=400)

    def move(self, data):
        x, y = int(data["x"]), int(data["y"])
        if not REC.cfg["onvif"] or x not in (-1, 0, 1) or y not in (-1, 0, 1):
            return "This camera can't be moved from here."
        try:
            if x or y:
                MOVE.go(x, y)
            else:
                MOVE.stop()
        except LoginRefused:
            MOVE.offset = None
            return "The camera refused the login for moving."
        except (OSError, ValueError) as error:
            return f"The camera didn't move: {error}"
        return ""

    def connect(self, data):
        ip = str(data["ip"])
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
            return "Enter the IP address as four numbers, like 192.168.1.20."
        cfg = {"ip": ip, "user": str(data["user"]),
               "password": str(data["password"]) or REC.cfg["password"],
               "keep_gb": min(max(float(data["keep_gb"]), 5), 20000)}
        found, problem = find_camera(cfg)
        if problem:
            return problem
        size = found.pop("size")
        REC.save(**cfg, **found)
        MOVE.offset = None
        REC.stop_process()  # if recording, it restarts with the new settings
        return f"Camera found ({size}). You can start recording."


if __name__ == "__main__":
    FFMPEG = find_ffmpeg()
    FOLDER.mkdir(parents=True, exist_ok=True)
    REC = Recorder()
    MOVE = Mover()
    VIEW = LiveView()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit("Camera Recorder seems to be running already: "
                 f"http://127.0.0.1:{PORT}")
    server.daemon_threads = True
    keep_awake()
    worker = threading.Thread(target=REC.loop, daemon=True)
    worker.start()
    print(f"Camera Recorder is running at http://127.0.0.1:{PORT}\n"
          "Keep this window open. Press Ctrl+C to stop.")
    if not os.environ.get("CAMERA_RECORDER_NO_BROWSER"):
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping")
    REC.quit = True
    MOVE.stop()
    REC.wake.set()
    worker.join(10)
