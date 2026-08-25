# probecam — UseePlus / "supercamera" USB endoscope on macOS & Raspberry Pi

Drives the `Geek szitman supercamera` USB borescope (`2ce3:3828`, i4season
"UseePlus") on any libusb host. The vendor only ships iOS/Android apps because
**the device is not UVC** — it speaks a proprietary bulk protocol.

Verified working: macOS 15 (Intel), 640x480 MJPEG, ~12 fps, two units
streaming simultaneously.

## Why the OS doesn't see it

It enumerates as an MFi/iAP2 composite device:

| Interface | Class | Name | Role |
|---|---|---|---|
| 0 | `ff/f0/00` | `iAP Interface` | iOS iAP2 transport — macOS `accessoryd` grabs this |
| 1 | `ff/f0/01` | `com.useeplus.protocol` | the real data pipe |

Interface 1 has **no endpoints on alt 0**; you must `SET_INTERFACE(1, alt=1)`
to expose bulk `OUT 0x01` / `IN 0x81`. Nothing on macOS/Linux claims IF1, so a
plain userspace libusb program can take it — no kext, no DKMS, no root.

## Protocol

    OUT  FF 55 FF 55 EE 10      handshake  (device replies FF 55 02 00 EE 10)
    OUT  BB AA 05 00 00         start stream  (frames begin ~155 ms later)
    OUT  BB AA 08 00 00         stop stream

Then read 944-byte packets from `0x81`. Each is a 12-byte header + MJPEG slice:

    [0:2]  AA BB    magic
    [2]    CID      0x07 / 0x0A = image, 0x05 = devinfo, 0x06 = open-stream
    [3:5]  LE16     length = payload_len + 7   (= packet_len - 5)
    [5]    u8       frame counter — increments per frame, marks reassembly boundary
    [6:8]           flags (shutter button / g-sensor / zoom)
    [8:12]          rotating marker u32
    [12:]           JPEG bytes

Concatenate payloads; a frame is complete when byte[5] changes. Validate that
it runs `FF D8 FF` … `FF D9`. Using byte[5] rather than carving on JPEG markers
alone is what eliminates corrupt frames.

**Never send `BB AA 06 00 00` mid-stream** — it kills transmission.

This unit is fixed 640x480 and exposes no LED or resolution commands
(`BB AA 0B ...` is a no-op here).

## Install

    pip3 install --user pyusb
    brew install libusb          # macOS
    sudo apt install libusb-1.0-0 python3-usb   # Debian / Raspberry Pi OS

On Linux/Pi also install the udev rule so you don't need root:

    sudo cp 99-supercamera.rules /etc/udev/rules.d/
    sudo udevadm control --reload-rules && sudo udevadm trigger

## Use

    ./probecam.py --list                    # enumerate attached probes
    ./probecam.py -s shot.jpg               # single snapshot
    ./probecam.py --fps 5 --stats           # benchmark

### Choosing which probe

    ./probecam.py -i 1 -s shot.jpg          # by index
    ./probecam.py -p 3 -s shot.jpg          # by physical USB port  <-- preferred

`--index` sorts by USB *address*, which is handed out in plug order — unplug and
replug the two probes in the other order and 0/1 swap. `--port` is the physical
port on the controller and does not move. Both probes report the **same serial
number** (`022018050100030`), so the serial cannot tell them apart.

`--list` shows both handles:

    [0] bus 20 addr 1 port 4  supercamera (Geek szitman)
    [1] bus 20 addr 2 port 3  supercamera (Geek szitman)

To learn which port is which physical probe, cover one lens and snapshot both.

Live view:

    ./probecam.py --view            # low-latency window, flags already tuned

Or pipe the raw MJPEG stream yourself. **Use these flags** — plain
`ffplay -f mjpeg -i -` lags by several seconds:

    ./probecam.py | ffplay -probesize 32 -analyzeduration 0 \
        -fflags nobuffer -flags low_delay -sync ext -framedrop \
        -vf setpts=0 -f mjpeg -i -

ffplay's default `analyzeduration` is 5 s: it buffers that much of the stream
just to identify it before drawing anything, and on a live source that turns
into permanent lag. Measured time-to-first-frame here: **4.66 s default vs
0.86 s tuned**.

Note the lag is purely a player artifact — the USB side is clean. The sensor
emits ~12.4 fps and stopping the stream drains a backlog of only ~1 frame, so
nothing queues up in the driver.

Record:

    ./probecam.py -n 300 | ffmpeg -f mjpeg -framerate 12 -i - -c:v libx264 -pix_fmt yuv420p out.mp4

Both probes at once:

    ./probecam.py -p 4 | ffplay -f mjpeg -i - &
    ./probecam.py -p 3 | ffplay -f mjpeg -i - &

## Raspberry Pi

The script above works as-is. To make it look like a normal webcam to any app
(OBS, Chrome, motion, OpenCV via `/dev/video0`), pipe into v4l2loopback:

    sudo apt install v4l2loopback-dkms v4l-utils ffmpeg
    sudo modprobe v4l2loopback video_nr=10 card_label="Endoscope" exclusive_caps=1
    ./probecam.py | ffmpeg -f mjpeg -i - -f v4l2 -pix_fmt yuv420p /dev/video10

Then `/dev/video10` is a standard V4L2 device.

Alternative: a kernel module exists that does this natively —
<https://github.com/ollyoid/useeplus-linux-v4l2-driver> — but the userspace
route above needs no DKMS build and survives kernel upgrades.

## Credits

Protocol previously reverse-engineered from the Android APK by
[Tibiaworx/usee-plus-camera](https://github.com/Tibiaworx/usee-plus-camera);
see also [hbens/geek-szitman-supercamera](https://github.com/hbens/geek-szitman-supercamera)
and [ollyoid/useeplus-linux-v4l2-driver](https://github.com/ollyoid/useeplus-linux-v4l2-driver).
Header field layout re-derived and validated against live hardware here.
