#!/usr/bin/env python3
"""
probecam - drive the "Geek szitman / supercamera" (UseePlus, i4season) USB
           endoscope on any libusb host: macOS, Linux, Raspberry Pi.

The device is NOT UVC, which is why macOS/Linux show no camera. It enumerates
as an MFi/iAP2 composite device (2ce3:3828):

  IF0  0xff/0xf0/0x00  "iAP Interface"          iOS iAP2 transport  (ignore)
  IF1  0xff/0xf0/0x01  "com.useeplus.protocol"  data pipe -- NEEDS ALT 1
       alt0: no endpoints    alt1: bulk OUT 0x01 / bulk IN 0x81

Wire protocol
  OUT  FF 55 FF 55 EE 10   handshake  (device replies FF 55 02 00 EE 10)
  OUT  BB AA 05 00 00      start stream   (frames begin ~155 ms later)
  OUT  BB AA 08 00 00      stop stream
  IN   944-byte packets, 12-byte header + MJPEG slice:
         [0:2] AA BB  magic
         [2]   CID    0x07/0x0A = image, 0x05 = devinfo, 0x06 = open-stream
         [3:5] LE16   length = payload_len + 7  (= packet_len - 5)
         [5]   u8     frame counter, increments per frame -> reassembly boundary
         [6:8]        flags (shutter button / g-sensor / zoom)
         [8:12]       rotating marker u32
         [12:]        JPEG bytes
  Never send BB AA 06 00 00 mid-stream: it kills transmission.

Sensor is fixed 640x480 MJPEG; this unit has no LED or resolution commands.
"""
import argparse, subprocess, sys, time
import usb.core, usb.util

# ffplay defaults spend ~5 s on stream analysis before showing anything, which
# shows up as a multi-second lag on a live source. These flags cut time-to-first
# -frame from ~4.7 s to ~0.9 s and stop a display queue from building up.
FFPLAY_CMD = [
    "ffplay", "-hide_banner", "-loglevel", "error",
    "-probesize", "32", "-analyzeduration", "0",   # don't pre-buffer to identify the stream
    "-fflags", "nobuffer", "-flags", "low_delay",
    "-sync", "ext",                                # pace on arrival, not on PTS
    "-framedrop",
    "-vf", "setpts=0",                             # display each frame immediately
    "-autoexit",                                   # close when the stream ends
    "-window_title", "probecam",
    "-f", "mjpeg", "-i", "-",
]

VID, PID = 0x2ce3, 0x3828
IF, ALT, EP_OUT, EP_IN = 1, 1, 0x01, 0x81
HDR = 12
CID_IMAGE = (0x07, 0x0A)
HANDSHAKE = bytes([0xFF, 0x55, 0xFF, 0x55, 0xEE, 0x10])
START     = bytes([0xBB, 0xAA, 0x05, 0x00, 0x00])
STOP      = bytes([0xBB, 0xAA, 0x08, 0x00, 0x00])


def find_all():
    return sorted(usb.core.find(find_all=True, idVendor=VID, idProduct=PID),
                  key=lambda d: (d.bus, d.address))


class Camera:
    def __init__(self, dev):
        self.d = dev
        usb.util.claim_interface(self.d, IF)
        self.d.set_interface_altsetting(interface=IF, alternate_setting=ALT)
        self.stats = {"packets": 0, "bad_hdr": 0, "frames": 0, "dropped": 0}
        self._drain()

    def _drain(self):
        while True:
            try: self.d.read(EP_IN, 65536, timeout=100)
            except Exception: return

    def start(self):
        self.d.write(EP_OUT, HANDSHAKE, timeout=1000)
        time.sleep(0.2)
        self.d.write(EP_OUT, START, timeout=1000)

    def stop(self):
        try: self.d.write(EP_OUT, STOP, timeout=1000)
        except Exception: pass
        try: usb.util.release_interface(self.d, IF)
        except Exception: pass
        try: usb.util.dispose_resources(self.d)
        except Exception: pass

    def frames(self, timeout=2000, stall_limit=5):
        """Yield complete, validated JPEG frames.

        Gives up after `stall_limit` consecutive read timeouts so a wedged
        device can never leave the interface claimed forever.
        """
        cur = bytearray()
        cur_id = None
        stalls = 0
        while True:
            try:
                p = bytes(self.d.read(EP_IN, 65536, timeout=timeout))
            except usb.core.USBTimeoutError:
                stalls += 1
                if stalls >= stall_limit:
                    raise RuntimeError(
                        f"camera stalled: no data for {stall_limit * timeout / 1000:.0f}s")
                continue
            stalls = 0
            self.stats["packets"] += 1

            # validate header
            if len(p) < HDR or p[0] != 0xAA or p[1] != 0xBB or p[2] not in CID_IMAGE:
                self.stats["bad_hdr"] += 1
                continue
            declared = (p[3] | (p[4] << 8)) - 7          # payload length
            payload = p[HDR:]
            if declared != len(payload):                 # truncated / desynced
                self.stats["bad_hdr"] += 1
                continue

            fid = p[5]
            if cur_id is None:
                cur_id = fid
            elif fid != cur_id:                          # frame boundary
                f = bytes(cur)
                if f.startswith(b'\xff\xd8\xff') and f.endswith(b'\xff\xd9'):
                    self.stats["frames"] += 1
                    yield f
                else:
                    self.stats["dropped"] += 1
                cur = bytearray()
                cur_id = fid
            cur += payload


def main():
    p = argparse.ArgumentParser(description="UseePlus / supercamera USB endoscope driver")
    p.add_argument("-l", "--list", action="store_true", help="list attached cameras")
    p.add_argument("-i", "--index", type=int, default=0, help="camera index (default 0)")
    p.add_argument("-p", "--port", type=int, metavar="N",
                   help="select by physical USB port number (stable across replug; "
                        "overrides --index)")
    p.add_argument("-s", "--snapshot", metavar="FILE", help="save one JPEG and exit")
    p.add_argument("-f", "--fps", type=float, metavar="SEC", help="measure fps for SEC seconds")
    p.add_argument("-n", "--count", type=int, default=0, help="stop after N frames (0=infinite)")
    p.add_argument("-v", "--view", action="store_true",
                   help="open a low-latency live window via ffplay")
    p.add_argument("--stats", action="store_true", help="print packet stats on exit")
    a = p.parse_args()

    devs = find_all()
    if not devs:
        print("no supercamera (2ce3:3828) found", file=sys.stderr); return 1
    if a.list:
        for n, d in enumerate(devs):
            print(f"[{n}] bus {d.bus} addr {d.address} port {getattr(d, 'port_number', '?')}  "
                  f"{usb.util.get_string(d, d.iProduct)} ({usb.util.get_string(d, d.iManufacturer)})")
        return 0

    if a.port is not None:
        match = [d for d in devs if getattr(d, "port_number", None) == a.port]
        if not match:
            print(f"no camera on port {a.port}; available: "
                  f"{[getattr(d, 'port_number', None) for d in devs]}", file=sys.stderr)
            return 1
        dev = match[0]
    else:
        if a.index >= len(devs):
            print(f"index {a.index} out of range ({len(devs)} found)", file=sys.stderr); return 1
        dev = devs[a.index]

    cam = Camera(dev)
    cam.start()
    try:
        if a.snapshot:
            f = next(cam.frames())
            open(a.snapshot, "wb").write(f)
            print(f"wrote {a.snapshot} ({len(f)} bytes)", file=sys.stderr)
        elif a.fps:
            t0 = time.time()
            for _ in cam.frames():
                if time.time() - t0 >= a.fps: break
            dt = time.time() - t0
            print(f"{cam.stats['frames']} frames in {dt:.2f}s = {cam.stats['frames']/dt:.1f} fps",
                  file=sys.stderr)
        elif a.view:
            proc = subprocess.Popen(FFPLAY_CMD, stdin=subprocess.PIPE)
            try:
                for f in cam.frames():
                    proc.stdin.write(f); proc.stdin.flush()
                    if a.count and cam.stats["frames"] >= a.count: break
            finally:
                try: proc.stdin.close()
                except Exception: pass
                proc.wait()
        else:
            for f in cam.frames():
                sys.stdout.buffer.write(f); sys.stdout.buffer.flush()
                if a.count and cam.stats["frames"] >= a.count: break
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    except RuntimeError as e:
        print(e, file=sys.stderr)
        cam.stop()
        return 1
    finally:
        cam.stop()
        if a.stats: print(cam.stats, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
