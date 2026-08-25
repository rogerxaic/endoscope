#!/usr/bin/env python3
"""
probecam_server - serve the UseePlus/supercamera USB endoscope over HTTP so
                  Home Assistant can consume it as a normal MJPEG camera.

The sensor already emits MJPEG, and HA's `mjpeg` camera platform consumes
MJPEG, so nothing is ever transcoded: USB -> HTTP -> HA, JPEG the whole way.

Endpoints
    /stream.mjpeg   multipart/x-mixed-replace live stream  (HA mjpeg_url)
    /snapshot.jpg   single JPEG                            (HA still_image_url)
    /healthz        plain-text status

The USB capture is started lazily on the first client and stopped again
`--idle` seconds after the last one disconnects, so the probe is not lit up
24/7 for a camera that only matters when the doorbell rings.

    ./probecam_server.py --port-usb 4 --listen 0.0.0.0:8081
"""
import argparse, io, json, os, shutil, socket, subprocess, sys, threading, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from probecam import Camera, find_all

BOUNDARY = "probecamframe"
CLIP_DIR = os.path.expanduser("~/probecam/clips")


def record_clip(broker, seconds, prefix="clip"):
    """Record `seconds` of video to CLIP_DIR. Runs in the calling thread."""
    if not shutil.which("ffmpeg"):
        print("[record] ffmpeg not installed", file=sys.stderr); return None
    os.makedirs(CLIP_DIR, exist_ok=True)
    out = os.path.join(CLIP_DIR, datetime.now().strftime(f"{prefix}-%Y%m%d-%H%M%S.mp4"))
    slot = broker.subscribe()
    proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "mjpeg", "-framerate", "12", "-i", "-",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out],
        stdin=subprocess.PIPE)
    end = time.time() + seconds
    try:
        while time.time() < end:
            try: proc.stdin.write(slot.get(timeout=5.0))
            except TimeoutError: break
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        broker.unsubscribe(slot)
        try: proc.stdin.close()
        except Exception: pass
        proc.wait()
        print(f"[record] wrote {out}", file=sys.stderr)
    return out


class MotionWatcher:
    """Frame-differencing motion detector.

    Uses Pillow's draft() mode, which asks libjpeg for a scaled DCT decode, so a
    640x480 JPEG comes back as 80x60 grayscale almost for free -- ~1800 fps of
    headroom on a laptop, far more than the 12 fps the sensor produces.

    Enabling this pins a permanent subscriber, so the USB stream runs
    continuously instead of starting lazily.
    """

    def __init__(self, broker, threshold=8.0, frames=2, cooldown=20.0,
                 record_seconds=0.0, webhook=None):
        self.broker = broker
        self.threshold = threshold      # mean abs pixel delta, 0-255
        self.frames = frames            # consecutive frames over threshold
        self.cooldown = cooldown
        self.record_seconds = record_seconds
        self.webhook = webhook
        self.active = False
        self.last_motion = None
        self.last_score = 0.0
        self.events = 0
        self._prev = None
        self._hits = 0
        self._until = 0.0

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _grey(self, jpeg):
        from PIL import Image
        im = Image.open(io.BytesIO(jpeg))
        im.draft("L", (80, 60))          # scaled decode -- the cheap part
        return im.convert("L").resize((80, 60)).tobytes()

    def _score(self, a, b):
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)

    def _run(self):
        slot = self.broker.subscribe()   # pinned: keeps the camera streaming
        print(f"[motion] watching (threshold={self.threshold} "
              f"frames={self.frames} cooldown={self.cooldown}s)", file=sys.stderr)
        while True:
            try:
                frame = slot.get(timeout=30.0)
            except TimeoutError:
                continue
            try:
                cur = self._grey(frame)
            except Exception:
                continue
            if self._prev is not None:
                self.last_score = self._score(self._prev, cur)
                if self.last_score >= self.threshold:
                    self._hits += 1
                    if self._hits >= self.frames and time.time() > self._until:
                        self._trigger()
                else:
                    self._hits = 0
            self._prev = cur
            self.active = time.time() < self._until

    def _trigger(self):
        self._until = time.time() + self.cooldown
        self.events += 1
        self.last_motion = datetime.now().isoformat(timespec="seconds")
        print(f"[motion] EVENT score={self.last_score:.1f} "
              f"(#{self.events})", file=sys.stderr)
        if self.record_seconds:
            threading.Thread(target=record_clip,
                             args=(self.broker, self.record_seconds, "motion"),
                             daemon=True).start()
        if self.webhook:
            threading.Thread(target=self._post, daemon=True).start()

    def _post(self):
        import urllib.request
        body = json.dumps({"score": round(self.last_score, 2),
                           "at": self.last_motion}).encode()
        try:
            req = urllib.request.Request(
                self.webhook, data=body,
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            print(f"[motion] webhook failed: {e}", file=sys.stderr)


class Broker:
    """Owns the single USB camera and fans frames out to N HTTP clients."""

    def __init__(self, port=None, index=0, idle=10.0):
        self.port, self.index, self.idle = port, index, idle
        self.lock = threading.Lock()
        self.subs = set()               # set of per-client frame slots
        self.thread = None
        self.running = False
        self.last_frame = None
        self.last_error = None
        self.frames_served = 0

    # -- device selection ------------------------------------------------
    def _pick(self):
        devs = find_all()
        if not devs:
            raise RuntimeError("no supercamera (2ce3:3828) attached")
        if self.port is not None:
            for d in devs:
                if getattr(d, "port_number", None) == self.port:
                    return d
            raise RuntimeError(f"no camera on USB port {self.port}")
        if self.index >= len(devs):
            raise RuntimeError(f"index {self.index} out of range")
        return devs[self.index]

    # -- capture thread --------------------------------------------------
    def _capture(self):
        cam = None
        try:
            cam = Camera(self._pick())
            cam.start()
            self.last_error = None
            for frame in cam.frames():
                self.last_frame = frame
                self.frames_served += 1
                with self.lock:
                    if not self.subs and self._idle_expired():
                        break
                    for slot in self.subs:
                        slot.put(frame)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            print(f"[capture] {self.last_error}", file=sys.stderr)
        finally:
            if cam:
                try: cam.stop()
                except Exception: pass
            self.running = False
            print("[capture] stopped", file=sys.stderr)

    def _idle_expired(self):
        return time.time() - self.idle_since > self.idle

    # -- subscription ----------------------------------------------------
    def subscribe(self):
        slot = Slot()
        with self.lock:
            self.subs.add(slot)
            self._ensure_running()
        return slot

    def unsubscribe(self, slot):
        with self.lock:
            self.subs.discard(slot)
            self.idle_since = time.time()

    def _ensure_running(self):
        self.idle_since = time.time()
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._capture, daemon=True)
            self.thread.start()

    def grab(self, timeout=5.0):
        """One fresh frame, starting the camera if needed."""
        slot = self.subscribe()
        try:
            return slot.get(timeout=timeout)
        finally:
            self.unsubscribe(slot)


class Slot:
    """A one-deep mailbox. Keeping only the newest frame is what stops a slow
    HTTP client from building the multi-second backlog we hit with ffplay."""

    def __init__(self):
        self.cv = threading.Condition()
        self.frame = None

    def put(self, frame):
        with self.cv:
            self.frame = frame
            self.cv.notify()

    def get(self, timeout=5.0):
        deadline = time.time() + timeout
        with self.cv:
            while self.frame is None:
                if not self.cv.wait(max(0.0, deadline - time.time())):
                    raise TimeoutError("no frame")
            f, self.frame = self.frame, None
            return f


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    broker = None
    motion = None

    def log_message(self, fmt, *a):
        print(f"[http] {self.address_string()} {fmt % a}", file=sys.stderr)

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        q = parse_qs(u.query)
        if path in ("/stream.mjpeg", "/stream", "/"):
            self.stream()
        elif path in ("/snapshot.jpg", "/snapshot", "/still.jpg"):
            self.snapshot()
        elif path == "/record":
            self.record(float(q.get("seconds", ["20"])[0]))
        elif path == "/motion":
            self.motion_state()
        elif path == "/healthz":
            self.health()
        else:
            self.send_error(404, "try /stream.mjpeg /snapshot.jpg /record /motion /healthz")

    def record(self, seconds):
        """Record a clip on the Pi. HA's mjpeg platform can't do camera.record,
        so the recording lives here where the frames already are."""
        seconds = max(1.0, min(seconds, 300.0))
        if not shutil.which("ffmpeg"):
            self.send_error(503, "ffmpeg not installed"); return
        threading.Thread(target=record_clip,
                         args=(self.broker, seconds, "doorbell"), daemon=True).start()
        self._text(202, f"recording {seconds:.0f}s -> {CLIP_DIR}\n")

    def motion_state(self):
        m = self.motion
        if not m:
            self._text(200, json.dumps({"enabled": False}) + "\n", "application/json")
            return
        self._text(200, json.dumps({
            "enabled": True, "active": m.active, "events": m.events,
            "last_motion": m.last_motion, "score": round(m.last_score, 2),
            "threshold": m.threshold,
        }) + "\n", "application/json")

    def _text(self, code, body, ctype="text/plain"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def health(self):
        b = self.broker
        self._text(200, f"running={b.running} clients={len(b.subs)} "
                        f"frames={b.frames_served} error={b.last_error}\n")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--listen", default="0.0.0.0:8081", help="host:port (default 0.0.0.0:8081)")
    p.add_argument("--port-usb", type=int, default=None,
                   help="select probe by physical USB port (stable across replug)")
    p.add_argument("--index", type=int, default=0, help="select probe by index")
    p.add_argument("--idle", type=float, default=10.0,
                   help="seconds to keep the USB stream alive after the last client")
    p.add_argument("--motion", action="store_true",
                   help="enable motion detection (pins the stream on continuously)")
    p.add_argument("--motion-threshold", type=float, default=8.0,
                   help="mean pixel delta 0-255 that counts as motion (default 8)")
    p.add_argument("--motion-frames", type=int, default=2,
                   help="consecutive frames over threshold before firing (default 2)")
    p.add_argument("--motion-cooldown", type=float, default=20.0,
                   help="seconds to ignore further motion after an event")
    p.add_argument("--motion-record", type=float, default=0.0,
                   help="seconds of video to record on each motion event (0=off)")
    p.add_argument("--motion-webhook", default=None,
                   help="POST JSON here on motion, e.g. http://HA:8123/api/webhook/ID")
    a = p.parse_args()

    host, _, port = a.listen.rpartition(":")
    Handler.broker = Broker(port=a.port_usb, index=a.index, idle=a.idle)
    if a.motion:
        Handler.motion = MotionWatcher(
            Handler.broker, threshold=a.motion_threshold, frames=a.motion_frames,
            cooldown=a.motion_cooldown, record_seconds=a.motion_record,
            webhook=a.motion_webhook)
        Handler.motion.start()
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    srv.daemon_threads = True
    ip = socket.gethostbyname(socket.gethostname())
    print(f"probecam_server on http://{host or '0.0.0.0'}:{port}  (this host: {ip})\n"
          f"  stream   http://{ip}:{port}/stream.mjpeg\n"
          f"  snapshot http://{ip}:{port}/snapshot.jpg", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
