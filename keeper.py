#!/usr/bin/env python3
"""NZXT Kraken Keeper — unified fan-curve + LCD-gauge daemon.

Replaces liquidctl.service, kraken-fan-curve.service, and kraken-lcd.service
with a single process that serialises all USB device access.
"""

import fcntl
import glob
import io
import logging
import math
import os
import signal
import socket
import struct
import sys
import tempfile
import time

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LOOP_INTERVAL = 3          # seconds between fan updates
LCD_MIN_CHANGE = 1         # only re-upload LCD when temp changes by >= this
HEALTH_CHECK_EVERY = 10    # loop iterations between status health-checks
REINIT_MAX_RETRIES = 3     # re-init attempts before USB reset
USB_RESET_IOCTL = 0x5514   # USBDEVFS_RESET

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
        _sd_sock.sendto(state.encode(), _sd_addr)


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
    max_ccd = 0.0
    max_die = 0.0
    for hwmon in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            name = open(f"{hwmon}/name").read().strip()
        except OSError:
            continue
        if name != "k10temp":
            continue
        for lf in glob.glob(f"{hwmon}/temp*_label"):
            try:
                label = open(lf).read().strip()
            except OSError:
                continue
            inp = lf.replace("_label", "_input")
            try:
                val = int(open(inp).read().strip()) / 1000.0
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
# LCD gauge rendering (from kraken-lcd-gauge.py)
# ---------------------------------------------------------------------------


def _find_font(candidates, size):
    for p in candidates:
        if os.path.isfile(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _temp_to_color(t):
    t = max(0, min(100, t))
    f = t / 100
    return (0, 0, int(0x08 + (0xAA - 0x08) * f))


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
    draw.text((temp_bbox[2] - 2, temp_bbox[1]), "\u00b0",
              fill=TEXT_COLOR, font=font_deg, anchor="lt")
    draw.text((LCD_CENTER, LCD_CENTER + 65), "celsius",
              fill=UNIT_COLOR, font=font_small, anchor="mm")
    draw.text((LCD_CENTER, LCD_CENTER + 100), "CPU",
              fill=LABEL_COLOR, font=font_small, anchor="mm")
    return img

# ---------------------------------------------------------------------------
# USB reset via sysfs (last resort)
# ---------------------------------------------------------------------------


def usb_reset_device(vendor_id=0x1E71):
    """Find the USB devnode for *vendor_id* and issue a USBDEVFS_RESET ioctl."""
    for dev in glob.glob("/sys/bus/usb/devices/[0-9]*"):
        try:
            vid = int(open(f"{dev}/idVendor").read().strip(), 16)
        except (OSError, ValueError):
            continue
        if vid != vendor_id:
            continue
        busnum = open(f"{dev}/busnum").read().strip()
        devnum = open(f"{dev}/devnum").read().strip()
        devnode = f"/dev/bus/usb/{int(busnum):03d}/{int(devnum):03d}"
        log.warning("performing USB reset on %s", devnode)
        try:
            fd = os.open(devnode, os.O_WRONLY)
            fcntl.ioctl(fd, USB_RESET_IOCTL, 0)
            os.close(fd)
            time.sleep(3)
            return True
        except OSError as exc:
            log.error("USB reset failed: %s", exc)
    return False

# ---------------------------------------------------------------------------
# Device wrapper — retry + recovery
# ---------------------------------------------------------------------------


class KrakenKeeper:
    def __init__(self):
        self.dev = None
        self._consecutive_failures = 0
        # Use install dir for temp image — avoids /tmp permission issues
        # when running as root via systemd
        install_dir = os.path.dirname(os.path.abspath(__file__))
        self._tmp_img = os.path.join(install_dir, ".gauge.png")

    # -- connection / init --------------------------------------------------

    def find_and_connect(self):
        from liquidctl import find_liquidctl_devices
        devs = list(find_liquidctl_devices())
        for d in devs:
            if "Kraken" in d.description:
                self.dev = d
                self.dev.connect()
                log.info("connected: %s", d.description)
                return True
        log.error("no Kraken device found")
        return False

    def initialize(self):
        try:
            status = self.dev.initialize(direct_access=True)
            log.info("initialized: %s", status)
            self._consecutive_failures = 0
            return True
        except Exception as exc:
            log.error("initialize failed: %s", exc)
            return False

    def disconnect(self):
        if self.dev:
            try:
                self.dev.disconnect()
            except Exception:
                pass
            self.dev = None

    # -- retried device operations ------------------------------------------

    _SENTINEL = object()

    def _retry(self, func, label, retries=3, backoff=2.0):
        for attempt in range(1, retries + 1):
            try:
                func()
                self._consecutive_failures = 0
                return True
            except Exception as exc:
                log.warning("%s attempt %d/%d failed: %s",
                            label, attempt, retries, exc)
                if attempt < retries:
                    time.sleep(backoff * attempt)
        self._consecutive_failures += 1
        return False

    def set_fan(self, duty):
        def _do():
            self.dev.set_fixed_speed("fan", duty, direct_access=True)
        self._retry(_do, f"set fan {duty}%")

    def set_pump(self, duty):
        def _do():
            self.dev.set_fixed_speed("pump", duty, direct_access=True)
        self._retry(_do, f"set pump {duty}%")

    def upload_lcd(self, img: Image.Image) -> bool:
        def _do():
            # Flush stale USB responses left by set_fixed_speed before
            # set_screen tries _read_until — critical for Kraken 2023 Elite
            self.dev.device.clear_enqueued_reports()
            img.save(self._tmp_img, "PNG")
            self.dev.set_screen("lcd", "static", self._tmp_img)
            log.info("LCD gauge uploaded")
        return self._retry(_do, "lcd upload")

    def health_check(self) -> bool:
        def _do():
            self.dev.get_status(direct_access=True)
        return self._retry(_do, "health check")

    # -- recovery -----------------------------------------------------------

    def recover(self):
        """Try to recover from a broken state: re-init, then USB reset."""
        for attempt in range(1, REINIT_MAX_RETRIES + 1):
            log.warning("recovery attempt %d/%d — re-initializing",
                        attempt, REINIT_MAX_RETRIES)
            self.disconnect()
            time.sleep(2)
            if self.find_and_connect() and self.initialize():
                log.info("recovery successful")
                return True
            time.sleep(2 * attempt)

        log.error("re-init failed %d times, attempting USB reset",
                  REINIT_MAX_RETRIES)
        self.disconnect()
        if usb_reset_device():
            time.sleep(5)
            if self.find_and_connect() and self.initialize():
                log.info("recovery after USB reset successful")
                return True
        log.critical("all recovery attempts exhausted")
        return False

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # Suppress liquidctl's extremely verbose per-point speed profile logging
    logging.getLogger("liquidctl").setLevel(logging.WARNING)

    _sd_init()

    kraken = KrakenKeeper()

    # --- initial connection -------------------------------------------------
    if not kraken.find_and_connect():
        log.critical("cannot find Kraken device — exiting")
        sys.exit(1)
    if not kraken.initialize():
        log.critical("cannot initialize Kraken device — exiting")
        sys.exit(1)

    # pump always 100%
    kraken.set_pump(PUMP_DUTY)

    # Upload LCD gauge immediately after init
    time.sleep(1)
    temp = read_cpu_temp()
    lcd_img = None
    if temp > 0:
        lcd_img = draw_gauge(temp)
        kraken.upload_lcd(lcd_img)
        last_lcd_temp = temp
    else:
        last_lcd_temp = -99

    sd_ready()
    log.info("daemon ready — entering main loop")
    loop_count = 0
    running = True

    def _handle_signal(signum, frame):
        nonlocal running
        log.info("received signal %d, shutting down", signum)
        running = False

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while running:
        try:
            temp = read_cpu_temp()
            if temp <= 0:
                log.warning("could not read CPU temp, skipping cycle")
                time.sleep(LOOP_INTERVAL)
                continue

            # --- fan control ------------------------------------------------
            duty = fan_duty(temp)
            kraken.set_fan(duty)

            # --- LCD gauge --------------------------------------------------
            # Kraken 2023 Elite firmware reverts LCD to default after ~10s,
            # so re-upload every cycle.  Only re-render when temp changes.
            if abs(temp - last_lcd_temp) >= LCD_MIN_CHANGE:
                lcd_img = draw_gauge(temp)
                last_lcd_temp = temp
            if lcd_img is not None:
                kraken.upload_lcd(lcd_img)

            # --- periodic health check --------------------------------------
            loop_count += 1
            if loop_count % HEALTH_CHECK_EVERY == 0:
                if not kraken.health_check():
                    log.warning("health check failed — starting recovery")
                    if not kraken.recover():
                        log.critical("recovery failed — exiting for systemd restart")
                        sys.exit(1)
                    # re-apply settings after recovery
                    kraken.set_pump(PUMP_DUTY)
                    kraken.set_fan(fan_duty(temp))
                    last_lcd_temp = -99  # force LCD re-upload

            # --- watchdog + status ------------------------------------------
            sd_watchdog()
            sd_status(f"CPU {temp:.0f}°C  fan {duty}%")
            log.info("CPU %.1f°C  fan %d%%", temp, duty)

        except Exception as exc:
            log.error("main loop error: %s", exc)
            if kraken._consecutive_failures >= 3:
                log.warning("too many consecutive failures — starting recovery")
                if not kraken.recover():
                    log.critical("recovery failed — exiting for systemd restart")
                    sys.exit(1)
                kraken.set_pump(PUMP_DUTY)
                last_lcd_temp = -99

        time.sleep(LOOP_INTERVAL)

    # --- shutdown -----------------------------------------------------------
    log.info("shutting down")
    kraken.disconnect()


if __name__ == "__main__":
    main()
