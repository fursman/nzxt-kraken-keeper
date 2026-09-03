#!/usr/bin/env python3
"""NZXT Kraken Keeper — zero-flicker LCD gauge + fan-curve daemon.

A single process owns the Kraken's USB interfaces: it renders a CPU
temperature gauge to the 640x640 LCD and drives the fan/pump curve.

Why this does not use liquidctl's set_screen()
----------------------------------------------
``set_screen()`` is built for one-shot uploads from the command line.  Every
call re-queries all sixteen firmware image buckets, hunts for a free one,
deletes it, re-allocates its memory region, uploads 1.6 MB of raw pixels, and
only then points the display at it.  That is ~24 USB round trips plus a PNG
round trip through the filesystem — roughly 400 ms — and while the bucket the
panel is reading from is being rewritten, the panel shows undefined content.

A daemon refreshing every few seconds cannot afford that.  The visible result
is the flashing and reverting to the stock screen that this rewrite exists to
eliminate.

So we speak the protocol directly:

  * Two firmware buckets are allocated once, at startup.  Allocation
    persists, so frames do not re-cut them.
  * Each frame is written into whichever bucket is *not* on screen, and only
    then is the display flipped to it, in one atomic command.  The panel is
    never pointed at a buffer that is being written.  (Double buffering.)
  * Between frames a single 64-byte bucket-switch acts as a keepalive.  That
    is what stops the firmware falling back to its built-in screen, and it
    costs one round trip instead of a full 1.6 MB re-upload.
  * Frames are encoded in memory.  Nothing touches the filesystem.

Cost per frame: 3 USB round trips.  Cost per keepalive: 1.

The protocol is documented in PROTOCOL.md.
"""

import argparse
import fcntl
import glob
import logging
import math
import os
import signal
import socket
import sys
import time

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Scheduling.  The loop ticks once a second and each job runs on its own
# period, so a slow fan write can never delay the LCD keepalive that keeps the
# stock screen away.
LOOP_INTERVAL = 1.0         # main tick
FAN_INTERVAL = 3.0          # re-apply fan/pump duty
LCD_REFRESH_INTERVAL = 6.0  # forced full frame even if the temperature is flat
HEALTH_INTERVAL = 30.0      # device status probe

LCD_MIN_CHANGE = 1          # °C of movement before a frame is re-rendered
MAX_CONSECUTIVE_FAILURES = 3
REINIT_MAX_RETRIES = 3
USB_RESET_IOCTL = 0x5514    # USBDEVFS_RESET

# Fan curve (CPU temp in °C → duty %)
FAN_TEMP_LOW = 50
FAN_TEMP_HIGH = 80
FAN_DUTY_MIN = 25
FAN_DUTY_MAX = 100
PUMP_DUTY = 100

# Gauge rendering
LCD_SIZE = 640
LCD_CENTER = LCD_SIZE // 2
DIAL_OUTER_R = 305
DIAL_INNER_R = 260
TICK_OUTER_R = 308
TICK_INNER_R = 255
LABEL_R = 235
ARC_START = 150
ARC_END = 390

BG_COLOR = (15, 15, 20)
DIAL_BG = (0, 0, 0x18)
TICK_COLOR = (0, 0, 0x55)
LABEL_COLOR = (0, 0, 0x88)
TEXT_COLOR = (255, 255, 255)
UNIT_COLOR = (0, 0, 0x88)

FONT_PATHS_BOLD = [
    "/home/user/.local/share/fonts/JetBrainsMonoNerdFontMono-Bold.ttf",
    "/usr/share/fonts/truetype/jetbrains-mono/JetBrainsMono-Bold.ttf",
]
FONT_PATHS_LIGHT = [
    "/usr/share/fonts/truetype/jetbrains-mono/JetBrainsMono-Light.ttf",
    "/home/user/.local/share/fonts/JetBrainsMonoNLNerdFont-Light.ttf",
]

log = logging.getLogger("keeper")

# ---------------------------------------------------------------------------
# Kraken USB protocol
# ---------------------------------------------------------------------------

HID_REPORT_LEN = 64
HID_READ_ATTEMPTS = 12
REPLY_OK_BYTE = 14          # index of the status byte in a command reply
BUCKET_DELETE_TIMEOUT_MS = 250

BULK_ENDPOINT = 0x02
BULK_CHUNK = 2 * 1024 * 1024  # matches liquidctl: one frame, one write

# Command opcodes (first bytes of an outgoing 64-byte report)
CMD_LCD_INFO = [0x30, 0x01]       # reply: 0x31 0x01
CMD_BUCKET_SETUP = [0x32, 0x01]
CMD_BUCKET_DELETE = [0x32, 0x02]  # reply: 0x33 0x02
CMD_XFER_START = [0x36, 0x01]
CMD_XFER_END = [0x36, 0x02]
CMD_XFER_PREP = [0x36, 0x03]
CMD_BUCKET_SWITCH = [0x38, 0x01]
CMD_SPEED_PROFILE = [0x72]
CMD_STATUS = [0x74, 0x01]

# Replies are the request prefix with the first byte incremented, so
# 30 01 -> 31 01 and 38 01 -> 39 01.  See Kraken._reply_prefix.

# Display source selected by CMD_BUCKET_SWITCH
MODE_LIQUID = 0x02          # firmware's built-in liquid-temperature screen
MODE_IMAGE = 0x04           # user image out of a bucket

# Preamble of the first bulk packet of an asset transfer
BULK_MAGIC = [0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98,
              0x76, 0x54, 0x32, 0x10]
ASSET_STATIC = 0x02         # still image (0x01 would be an animated GIF)
BULK_HEADER_LEN = len(BULK_MAGIC) + 8

# The panel takes 32-bit pixels as R, G, B, 0x00.
FRAME_BYTES = LCD_SIZE * LCD_SIZE * 4
# Buckets are allocated in 1 KiB blocks, and the header shares the bucket.
FRAME_BLOCKS = math.ceil((BULK_HEADER_LEN + FRAME_BYTES) / 1024)
LCD_TOTAL_BLOCKS = 24320    # firmware asset memory

# Speed channels: opcode suffix, min duty, max duty.
SPEED_CHANNELS = {
    "pump": ([0x01, 0x01, 0x00], 20, 100),
    "fan": ([0x02, 0x01, 0x01], 0, 100),
}
# A profile is one duty per °C over this range; a fixed speed is a flat curve.
PROFILE_TEMPS = range(20, 60)

VENDOR_ID = 0x1E71

# ---------------------------------------------------------------------------
# systemd watchdog
# ---------------------------------------------------------------------------

_sd_sock = None
_sd_addr = None


def _sd_init():
    global _sd_sock, _sd_addr
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    _sd_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    _sd_addr = addr


def sd_notify(state: str):
    if _sd_sock:
        try:
            _sd_sock.sendto(state.encode(), _sd_addr)
        except OSError:
            pass


def sd_ready():
    sd_notify("READY=1")


def sd_watchdog():
    sd_notify("WATCHDOG=1")


def sd_status(msg: str):
    sd_notify(f"STATUS={msg}")

# ---------------------------------------------------------------------------
# CPU temperature — k10temp hwmon
# ---------------------------------------------------------------------------


def read_cpu_temp() -> float:
    """Hottest CCD, falling back to Tdie.  Returns 0.0 if unreadable."""
    max_ccd = 0.0
    max_die = 0.0
    for hwmon in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            with open(f"{hwmon}/name") as fh:
                name = fh.read().strip()
        except OSError:
            continue
        if name != "k10temp":
            continue
        for lf in glob.glob(f"{hwmon}/temp*_label"):
            try:
                with open(lf) as fh:
                    label = fh.read().strip()
                with open(lf.replace("_label", "_input")) as fh:
                    val = int(fh.read().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            if label.startswith("Tccd"):
                max_ccd = max(max_ccd, val)
            elif label == "Tdie":
                max_die = max(max_die, val)
    return max_ccd if max_ccd > 0 else max_die

# ---------------------------------------------------------------------------
# Fan curve
# ---------------------------------------------------------------------------


def fan_duty(temp_c: float) -> int:
    if temp_c <= FAN_TEMP_LOW:
        return FAN_DUTY_MIN
    if temp_c >= FAN_TEMP_HIGH:
        return FAN_DUTY_MAX
    frac = (temp_c - FAN_TEMP_LOW) / (FAN_TEMP_HIGH - FAN_TEMP_LOW)
    return int(FAN_DUTY_MIN + frac * (FAN_DUTY_MAX - FAN_DUTY_MIN))

# ---------------------------------------------------------------------------
# LCD gauge rendering
# ---------------------------------------------------------------------------


def _find_font(candidates, size):
    for p in candidates:
        if os.path.isfile(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _temp_to_color(t):
    t = max(0, min(100, t))
    return (0, 0, int(0x08 + (0xAA - 0x08) * (t / 100)))


def _angle_for_temp(t):
    t = max(0, min(100, t))
    return ARC_START + (t / 100) * (ARC_END - ARC_START)


def draw_gauge(temp: float) -> Image.Image:
    img = Image.new("RGB", (LCD_SIZE, LCD_SIZE), BG_COLOR)
    draw = ImageDraw.Draw(img)
    font_big = _find_font(FONT_PATHS_BOLD, 130)
    font_label = _find_font(FONT_PATHS_LIGHT, 22)
    font_small = _find_font(FONT_PATHS_LIGHT, 28)

    bbox_o = (LCD_CENTER - DIAL_OUTER_R, LCD_CENTER - DIAL_OUTER_R,
              LCD_CENTER + DIAL_OUTER_R, LCD_CENTER + DIAL_OUTER_R)
    draw.arc(bbox_o, ARC_START, ARC_END,
             fill=DIAL_BG, width=DIAL_OUTER_R - DIAL_INNER_R)

    segments = max(1, int(temp * 2))
    for i in range(segments):
        t0 = (i / segments) * temp
        t1 = ((i + 1) / segments) * temp
        draw.arc(bbox_o, _angle_for_temp(t0), _angle_for_temp(t1),
                 fill=_temp_to_color(t0), width=DIAL_OUTER_R - DIAL_INNER_R)

    for deg_val in range(0, 101, 10):
        a = math.radians(_angle_for_temp(deg_val))
        cos_a, sin_a = math.cos(a), math.sin(a)
        draw.line([(LCD_CENTER + TICK_INNER_R * cos_a, LCD_CENTER + TICK_INNER_R * sin_a),
                   (LCD_CENTER + TICK_OUTER_R * cos_a, LCD_CENTER + TICK_OUTER_R * sin_a)],
                  fill=TICK_COLOR, width=2)
        draw.text((LCD_CENTER + LABEL_R * cos_a, LCD_CENTER + LABEL_R * sin_a),
                  str(deg_val), fill=LABEL_COLOR, font=font_label, anchor="mm")

    for deg_val in range(5, 101, 10):
        a = math.radians(_angle_for_temp(deg_val))
        cos_a, sin_a = math.cos(a), math.sin(a)
        draw.line([(LCD_CENTER + (TICK_INNER_R + 10) * cos_a,
                    LCD_CENTER + (TICK_INNER_R + 10) * sin_a),
                   (LCD_CENTER + TICK_OUTER_R * cos_a,
                    LCD_CENTER + TICK_OUTER_R * sin_a)],
                  fill=TICK_COLOR, width=1)

    needle_a = math.radians(_angle_for_temp(temp))
    nx = LCD_CENTER + (DIAL_INNER_R - 15) * math.cos(needle_a)
    ny = LCD_CENTER + (DIAL_INNER_R - 15) * math.sin(needle_a)
    draw.ellipse((nx - 6, ny - 6, nx + 6, ny + 6), fill=_temp_to_color(temp))

    temp_str = f"{temp:.0f}"
    draw.text((LCD_CENTER, LCD_CENTER - 15), temp_str,
              fill=TEXT_COLOR, font=font_big, anchor="mm")
    temp_bbox = draw.textbbox((LCD_CENTER, LCD_CENTER - 15), temp_str,
                              font=font_big, anchor="mm")
    # Degree sign: align top with number top, slight gap to the right
    font_deg = _find_font(FONT_PATHS_BOLD, 90)
    draw.text((temp_bbox[2] - 2, temp_bbox[1]), "°",
              fill=TEXT_COLOR, font=font_deg, anchor="lt")
    draw.text((LCD_CENTER, LCD_CENTER + 65), "celsius",
              fill=UNIT_COLOR, font=font_small, anchor="mm")
    draw.text((LCD_CENTER, LCD_CENTER + 100), "CPU",
              fill=LABEL_COLOR, font=font_small, anchor="mm")
    return img

# ---------------------------------------------------------------------------
# USB reset (last resort)
# ---------------------------------------------------------------------------


def usb_reset_device(vendor_id=VENDOR_ID):
    """Find the USB devnode for *vendor_id* and issue a USBDEVFS_RESET ioctl."""
    for dev in glob.glob("/sys/bus/usb/devices/[0-9]*"):
        try:
            with open(f"{dev}/idVendor") as fh:
                vid = int(fh.read().strip(), 16)
        except (OSError, ValueError):
            continue
        if vid != vendor_id:
            continue
        try:
            with open(f"{dev}/busnum") as fh:
                busnum = int(fh.read().strip())
            with open(f"{dev}/devnum") as fh:
                devnum = int(fh.read().strip())
        except (OSError, ValueError):
            continue
        devnode = f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
        log.warning("performing USB reset on %s", devnode)
        try:
            fd = os.open(devnode, os.O_WRONLY)
            try:
                fcntl.ioctl(fd, USB_RESET_IOCTL, 0)
            finally:
                os.close(fd)
            time.sleep(3)
            return True
        except OSError as exc:
            log.error("USB reset failed: %s", exc)
    return False

# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------


class DeviceError(Exception):
    """A device operation failed and the caller should count it as a fault."""


class Kraken:
    """Kraken 2023 Elite, driven over its raw protocol.

    liquidctl is used for what it is good at — enumerating the device, opening
    the HID and bulk handles, and running the vendor init sequence.  Everything
    on the hot path is issued directly, because liquidctl's ``set_screen()``
    re-discovers the whole bucket layout on every call (see module docstring).
    """

    def __init__(self):
        self.dev = None           # liquidctl driver instance
        self.hid = None           # 64-byte control reports
        self.bulk = None          # asset data endpoint
        self.orientation = 0
        self.lcd_ready = False
        self.failures = 0
        # Bucket currently on screen.  Frames go to the other one.
        self._front = 0
        self._shown = False       # has a real frame been flipped in yet?
        self._allocated = set()   # buckets we have cut and can transfer into
        self._frame_cache = None  # (cache key, encoded bytes)

    # -- connection ---------------------------------------------------------

    def connect(self):
        from liquidctl import find_liquidctl_devices

        for d in find_liquidctl_devices():
            if "Kraken" not in d.description:
                continue
            d.connect()
            self.dev = d
            self.hid = d.device
            self.bulk = getattr(d, "bulk_device", None)
            log.info("connected: %s", d.description)
            if self.bulk is None:
                log.error("no bulk endpoint — LCD disabled, fan control only")
            return True
        log.error("no Kraken device found")
        return False

    def initialize(self):
        """Vendor init, then bring up the LCD double buffer.

        A panel that will not come up is not fatal: the cooling half of the
        job matters more than the display, so we carry on without it rather
        than exit and leave the fans unmanaged.
        """
        self.lcd_ready = False
        status = self.dev.initialize(direct_access=True)
        log.info("initialized: %s",
                 ", ".join(f"{k} {v}{u}" for k, v, u in status))
        if self.bulk is not None:
            try:
                self._init_lcd()
            except Exception as exc:
                log.error("LCD unavailable, continuing with fan control: %s", exc)
        self.failures = 0

    def disconnect(self):
        self.lcd_ready = False
        self._shown = False
        self._allocated.clear()
        self._frame_cache = None
        if self.bulk is not None:
            # liquidctl's disconnect only closes the HID handle; the bulk
            # interface was claimed separately and would stay claimed across
            # a reconnect.
            try:
                self.bulk.release()
            except Exception:
                pass
        if self.dev is not None:
            try:
                self.dev.disconnect()
            except Exception:
                pass
        self.dev = self.hid = self.bulk = None

    # -- HID primitives -----------------------------------------------------

    def _write(self, data):
        self.hid.write(list(data) + [0x00] * (HID_REPORT_LEN - len(data)))

    def _read(self, timeout=None):
        if timeout is None:
            return self.hid.read(HID_REPORT_LEN)
        return self.hid.read(HID_REPORT_LEN, timeout=timeout)

    @staticmethod
    def _reply_prefix(data):
        """The prefix the firmware answers *data* with.

        Every request/response pair on this device increments the first byte
        and keeps the second: 30 01 -> 31 01, 36 01 -> 37 01, 38 01 -> 39 01.
        """
        return bytes((data[0] + 1, data[1]))

    def _write_read(self, data, timeout=None):
        """Issue a command and return *its own* reply.

        Matching on the prefix is not optional here.  Initialisation asks the
        device for a status report every half second (`70 02 ... B8`), so
        unsolicited `75 01` reports arrive between any two commands — and a
        fire-and-forget write leaves its acknowledgement queued behind it.
        Taking whatever report comes back next means reading someone else's
        mail and then testing byte 14 of it, which is pump RPM in a status
        report and passes the success check about half the time.
        """
        self._write(data)
        return self._read_until(self._reply_prefix(data), timeout)

    def _read_until(self, prefix, timeout=None):
        """Read reports until one starts with *prefix*, discarding the rest."""
        for _ in range(HID_READ_ATTEMPTS):
            msg = self._read(timeout)
            if bytes(msg[0:2]) == prefix:
                return msg
        raise DeviceError(f"no reply matching {prefix.hex()}")

    @staticmethod
    def _ok(reply):
        return (bool(reply) and len(reply) > REPLY_OK_BYTE
                and reply[REPLY_OK_BYTE] == 0x01)

    def _drain(self):
        """Drop stale replies.

        Fan writes are fire-and-forget, so their acknowledgements pile up in
        the HID queue.  Anything that reads a reply must clear them first or it
        will parse the wrong report.
        """
        self.hid.clear_enqueued_reports()

    # -- LCD ----------------------------------------------------------------

    def _switch_bucket(self, index, mode=MODE_IMAGE):
        return self._ok(self._write_read(CMD_BUCKET_SWITCH + [mode, index]))

    def _delete_bucket(self, index):
        """Free a bucket.  Failure is tolerated — it is usually already empty.

        Uses a short timeout because startup sweeps all sixteen: at the 5 s
        default, a device that stopped answering would stall init well past
        the point systemd gives up waiting for us.
        """
        try:
            return self._ok(self._write_read(CMD_BUCKET_DELETE + [index],
                                             timeout=BUCKET_DELETE_TIMEOUT_MS))
        except Exception as exc:
            log.debug("bucket %d delete got no answer: %s", index, exc)
            return False

    def _setup_bucket(self, index, start_block, blocks):
        addr = list(start_block.to_bytes(2, "little"))
        size = list(blocks.to_bytes(2, "little"))
        # The second index is the asset id, which the firmware expects to be
        # the bucket index plus one.
        return self._ok(self._write_read(
            CMD_BUCKET_SETUP + [index, index + 1] + addr + size + [0x01]))

    def _claim_bucket(self, index):
        """Make sure bucket *index* is allocated and ready to be written.

        Allocation persists, so in the steady state this is a no-op and a
        frame costs only the transfer plus the flip.  It is never issued
        blind: the firmware will not re-allocate a bucket that still holds
        data — liquidctl deletes one before every setup, and deletes it twice
        if it was occupied — so the delete has to come first.
        """
        if index in self._allocated:
            return
        self._delete_bucket(index)
        if not self._setup_bucket(index, index * FRAME_BLOCKS, FRAME_BLOCKS):
            # Occupied buckets need deleting twice; see _prepare_bucket in
            # liquidctl's kraken3 driver.
            self._delete_bucket(index)
            if not self._setup_bucket(index, index * FRAME_BLOCKS, FRAME_BLOCKS):
                raise DeviceError(f"could not allocate bucket {index}")
        self._allocated.add(index)

    def _init_lcd(self):
        """Claim the panel and carve out two frame buffers.

        Runs once per connection.  Afterwards a frame costs a bucket setup, a
        transfer and a flip — no discovery.
        """
        if FRAME_BLOCKS * 2 > LCD_TOTAL_BLOCKS:
            raise DeviceError("two frames do not fit in asset memory")

        self._drain()
        self._allocated.clear()
        self._shown = False

        # Orientation is applied host-side when encoding, so we need whatever
        # the user configured in CAM.
        info = self._write_read(CMD_LCD_INFO)
        self.orientation = info[0x1A]
        log.info("LCD: brightness %d%%, orientation %d°",
                 info[0x18], self.orientation * 90)

        self._write_read(CMD_XFER_PREP)

        # Drop back to the built-in screen before touching the buckets: the
        # firmware refuses to delete whichever one it is currently reading.
        # Clearing all sixteen means whatever CAM or a previous run left
        # behind cannot overlap the two we are about to place.
        self._switch_bucket(0, MODE_LIQUID)
        refused = [i for i in range(16) if not self._delete_bucket(i)]
        if refused:
            log.warning("buckets not cleared: %s", refused)
        time.sleep(0.3)

        for index in range(2):
            self._claim_bucket(index)

        # Names the bucket the next frame must avoid, not one worth showing —
        # both are uninitialised until the first show().  _shown keeps
        # keepalive() from flipping the panel onto that garbage.
        self._front = 1  # so the first frame lands in bucket 0
        self.lcd_ready = True
        log.info("LCD double buffer ready (2 x %d KiB)", FRAME_BLOCKS)

    def encode_frame(self, img: Image.Image) -> bytes:
        """Pack a PIL image into the panel's 32-bit pixel format.

        The panel wants R, G, B, 0x00 per pixel.  Building that by hand costs
        ~400k Python iterations per frame, so the padding byte is merged in as
        a zero-filled fourth band and Pillow writes the buffer in C.
        """
        if img.size != (LCD_SIZE, LCD_SIZE):
            img = img.resize((LCD_SIZE, LCD_SIZE))
        if self.orientation:
            img = img.rotate(self.orientation * -90)
        img = img.convert("RGB")
        r, g, b = img.split()
        pad = Image.new("L", img.size, 0)
        return Image.merge("RGBA", (r, g, b, pad)).tobytes()

    def show(self, img: Image.Image, cache_key=None) -> bool:
        """Draw *img* on the panel without a visible transition.

        The frame goes into the back buffer while the front buffer stays on
        screen, then one command flips them.  A failure part-way through leaves
        the front buffer intact, so a bad transfer is invisible rather than a
        flash of garbage.
        """
        if not self.lcd_ready:
            return False

        if cache_key is not None and self._frame_cache \
                and self._frame_cache[0] == cache_key:
            data = self._frame_cache[1]
        else:
            data = self.encode_frame(img)
            if cache_key is not None:
                self._frame_cache = (cache_key, data)

        back = 1 - self._front

        self._drain()
        self._claim_bucket(back)

        try:
            self._write_read(CMD_XFER_START + [back])
            try:
                header = bytes(BULK_MAGIC + [ASSET_STATIC, 0x00, 0x00, 0x00]) \
                    + len(data).to_bytes(4, "little")
                self.bulk.write(BULK_ENDPOINT, header)
                for off in range(0, len(data), BULK_CHUNK):
                    self.bulk.write(BULK_ENDPOINT, data[off:off + BULK_CHUNK])
            finally:
                # Always close the session.  Leaving one open would wedge the
                # next transfer, turning one bad frame into a stuck panel.
                self._write(CMD_XFER_END)
        except Exception:
            # Whatever is in that bucket now is junk of unknown length, so
            # make the next attempt re-cut it rather than transfer into it.
            self._allocated.discard(back)
            raise

        if not self._switch_bucket(back):
            raise DeviceError(f"could not flip to bucket {back}")
        self._front = back
        self._shown = True
        return True

    def keepalive(self) -> bool:
        """Re-assert the buffer already on screen.

        Left alone, the firmware reverts to its built-in screen after about ten
        seconds.  Re-selecting the current bucket resets that timer and changes
        nothing visually — one round trip instead of re-sending a frame the
        panel is already displaying.
        """
        if not (self.lcd_ready and self._shown):
            # Before the first frame, _front points at uninitialised asset
            # memory.  Flipping to it would paint garbage on the panel.
            return False
        self._drain()
        return self._switch_bucket(self._front)

    # -- fan / pump ---------------------------------------------------------

    def set_duty(self, channel, duty):
        """Apply a flat duty curve to *channel*.

        Fire-and-forget: the acknowledgement is left for the next _drain()
        rather than blocking the loop on a read we do not need.
        """
        cid, dmin, dmax = SPEED_CHANNELS[channel]
        duty = max(dmin, min(dmax, int(duty)))
        self._write(CMD_SPEED_PROFILE + cid + [duty] * len(PROFILE_TEMPS))
        return duty

    # -- status -------------------------------------------------------------

    def status(self):
        """Liquid temperature and pump/fan RPM, or None if unreadable."""
        self._drain()
        msg = self._write_read(CMD_STATUS)
        if not msg or len(msg) < 25:
            return None
        if msg[15] == 0xFF and msg[16] == 0xFF:
            raise DeviceError("firmware reported an invalid temperature")
        return {
            "liquid_c": msg[15] + msg[16] / 10,
            "pump_rpm": msg[18] << 8 | msg[17],
            "fan_rpm": msg[24] << 8 | msg[23],
        }

    # -- recovery -----------------------------------------------------------

    def recover(self):
        """Re-initialise, then power-cycle the port, then give up."""
        for attempt in range(1, REINIT_MAX_RETRIES + 1):
            log.warning("recovery attempt %d/%d — re-initialising",
                        attempt, REINIT_MAX_RETRIES)
            self.disconnect()
            time.sleep(2)
            try:
                if self.connect():
                    self.initialize()
                    log.info("recovery successful")
                    return True
            except Exception as exc:
                log.warning("recovery attempt failed: %s", exc)
            time.sleep(2 * attempt)

        log.error("re-init failed %d times, attempting USB reset",
                  REINIT_MAX_RETRIES)
        self.disconnect()
        if usb_reset_device():
            time.sleep(5)
            try:
                if self.connect():
                    self.initialize()
                    log.info("recovery after USB reset successful")
                    return True
            except Exception as exc:
                log.error("post-reset init failed: %s", exc)
        log.critical("all recovery attempts exhausted")
        return False

# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


def run_daemon():
    _sd_init()
    kraken = Kraken()

    running = True

    def _handle_signal(signum, _frame):
        nonlocal running
        log.info("received signal %d, shutting down", signum)
        running = False

    # Installed before the first USB call: bringing the device up can block
    # for a while, and a stop request during that window should not fall
    # through to default termination mid-transfer.
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        if not kraken.connect():
            log.critical("cannot find Kraken device — exiting")
            return 1
        kraken.initialize()
        kraken.set_duty("pump", PUMP_DUTY)
    except Exception as exc:
        log.critical("cannot initialise Kraken device: %s", exc)
        return 1

    frame = None
    frame_temp = None
    duty = FAN_DUTY_MIN
    # Zero makes every job run on the first tick.
    next_fan = next_lcd = next_health = 0.0
    ready = False

    while running:
        now = time.monotonic()
        try:
            temp = read_cpu_temp()
            if temp <= 0:
                # A sensor hiccup must not cost us the panel or get the daemon
                # killed, so hold the last frame up and keep the watchdog fed.
                # The fan keeps the duty already loaded into the firmware.
                log.warning("could not read CPU temp, holding last frame")
                kraken.keepalive()
                sd_watchdog()
                time.sleep(LOOP_INTERVAL)
                continue

            # --- fan / pump ---------------------------------------------
            # Deadlines advance before the call, not after: a throw here must
            # not leave the job due on every subsequent tick, which would turn
            # one bad read into a recovery three seconds later.
            if now >= next_fan:
                next_fan = now + FAN_INTERVAL
                duty = kraken.set_duty("fan", fan_duty(temp))

            # --- LCD ----------------------------------------------------
            # Re-render only when the reading actually moves.  Push a frame
            # when it does, and periodically regardless, so that even if a
            # keepalive goes missing the panel never gets close to reverting.
            # Compare whole degrees, which is what the gauge actually prints,
            # so a frame is drawn exactly when the reading on screen is wrong.
            reading = round(temp)
            stale = (frame_temp is None
                     or abs(reading - frame_temp) >= LCD_MIN_CHANGE)
            if stale:
                frame_temp = reading
                frame = draw_gauge(temp)

            # A panel that was never there is not a fault; one that stopped
            # working is, and must not be left silently dark.
            if kraken.bulk is not None:
                if frame is not None and (stale or now >= next_lcd):
                    next_lcd = now + LCD_REFRESH_INTERVAL
                    if not kraken.show(frame, cache_key=frame_temp):
                        raise DeviceError("LCD went away")
                elif not kraken.keepalive():
                    # The panel is about to fall back to the stock screen, so
                    # do not wait out the refresh interval — push next tick.
                    log.warning("keepalive refused, forcing a frame")
                    next_lcd = 0.0

            # --- health -------------------------------------------------
            if now >= next_health:
                next_health = now + HEALTH_INTERVAL
                st = kraken.status()
                if st:
                    log.info("CPU %.1f°C  fan %d%%  |  liquid %.1f°C  "
                             "pump %d rpm  fan %d rpm",
                             temp, duty, st["liquid_c"],
                             st["pump_rpm"], st["fan_rpm"])
                else:
                    log.warning("status report was truncated")

            kraken.failures = 0
            if not ready:
                sd_ready()
                ready = True
                log.info("daemon ready")

            sd_watchdog()
            sd_status(f"CPU {temp:.0f}°C  fan {duty}%")

        except Exception as exc:
            kraken.failures += 1
            log.error("cycle failed (%d/%d): %s",
                      kraken.failures, MAX_CONSECUTIVE_FAILURES, exc)
            if kraken.failures >= MAX_CONSECUTIVE_FAILURES:
                try:
                    if not kraken.recover():
                        log.critical(
                            "recovery failed — exiting for systemd restart")
                        return 1
                    kraken.set_duty("pump", PUMP_DUTY)
                except Exception as exc2:
                    # Dropping out again this soon means the device is gone;
                    # exit cleanly so systemd restarts us rather than dying
                    # inside the handler with a traceback.
                    log.critical("device lost during recovery: %s", exc2)
                    return 1
                frame_temp = None  # force a fresh frame
                next_fan = next_lcd = next_health = 0.0

        time.sleep(LOOP_INTERVAL)

    log.info("shutting down")
    kraken.disconnect()
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="NZXT Kraken fan-curve and LCD-gauge daemon.")
    parser.add_argument("--preview", metavar="PNG",
                        help="render the gauge to a file and exit (no hardware)")
    parser.add_argument("--temp", type=float,
                        help="temperature to use with --preview (default: live)")
    parser.add_argument("--verbose", action="store_true",
                        help="log every USB exchange")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    if not args.verbose:
        # liquidctl logs one line per point of every speed profile it sees.
        logging.getLogger("liquidctl").setLevel(logging.WARNING)

    if args.preview:
        temp = args.temp if args.temp is not None else (read_cpu_temp() or 45.0)
        draw_gauge(temp).save(args.preview)
        print(f"wrote {args.preview} at {temp:.0f}°C")
        return 0

    return run_daemon()


if __name__ == "__main__":
    sys.exit(main())
