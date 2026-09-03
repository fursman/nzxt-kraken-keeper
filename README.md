# nzxt-kraken-keeper

**A Linux daemon that keeps the NZXT Kraken 2023 Elite's LCD showing what you told it to.**

One process owns the USB device: it drives the LCD, applies a fan curve from CPU
temperature, and recovers on its own when the device misbehaves.

## Is this your problem?

If you run a Kraken with an LCD on Linux, you have probably hit at least one of these:

- The panel **flickers**, or flashes something garbled between frames.
- It **reverts to NZXT's built-in liquid-temperature screen** every few seconds,
  or after a while, and will not stay on your image.
- `liquidctl` prints **`(broken)`** next to the device.
- Writing the LCD and reading sensors at the same time causes **USB lockups**,
  `Resource busy`, or the device dropping off the bus until you power-cycle it.
- The LCD works right after boot and then quietly stops updating.

Those all have the same root cause, and this fixes them. The short version:
`liquidctl`'s `set_screen()` is built for one-shot CLI use, so using it as a
video loop costs ~24 USB round trips and a trip through the filesystem **per
frame**, which loses a race against the firmware's own revert timer. The
[protocol notes](PROTOCOL.md) explain what the firmware actually wants, and
[Why not liquidctl's `set_screen()`?](#why-not-liquidctls-set_screen)
has the measurements.

## What this is and is not

**It does:** drive the LCD reliably, run a CPU-temperature fan curve, survive
the device disappearing and coming back, and start at boot.

**It does not:** control the RGB ring, replace NZXT CAM, or work on Windows.
It is a small daemon and a systemd unit, not a desktop application.

It **uses** [liquidctl](https://github.com/liquidctl/liquidctl) for device
discovery, initialisation and sensor reads — this is not a fork or a
replacement, and none of it would exist without that project's work. What it
does differently is talk the LCD protocol directly instead of going through
`set_screen()` for every frame.

<p align="center">
  <img src="docs/gauge_preview.png" alt="LCD gauge showing CPU temperature" width="320">
  <br>
  <em>Custom CPU temperature gauge rendered live on the Kraken's 640x640 LCD</em>
</p>

---

## The Problem

The NZXT Kraken 2023 Elite (`1e71:300c`) is marked **"(broken)"** by liquidctl,
and the device is genuinely fussy: it exposes one USB HID interface, it tolerates
exactly one thing talking to it, and its firmware reverts the LCD to a built-in
screen if left alone for about ten seconds.

That combination punishes the obvious design. Wanting a fan curve *and* a live
LCD naturally leads to two or three cooperating pieces — a service to
initialise the device, a loop reading temperature and writing fan duty, another
loop rendering and uploading frames. Each is reasonable alone. Together they
contend for the one interface, and you get **USB lockups, LCD flicker, blank
screens, and reversion to the stock screen**, often needing a power-cycle to
clear, sometimes breaking again minutes later.

Three further things bite even a single-process design:

- Without **udev rules**, USB autosuspend drops the device off the bus.
- Without **blacklisting `nzxt_kraken3`**, the in-kernel hwmon driver fights
  liquidctl for the HID interface.
- Without **recovery**, one transient USB error ends the daemon and the panel
  quietly falls back to the stock screen until you notice.

This project's answer is one process that owns the device, and a frame path
cheap enough to stay ahead of the firmware's revert timer.

## The Solution

One daemon. One process. One USB connection. Everything serialized.

```
nzxt-kraken-keeper
    keeper.py                     Main daemon
    PROTOCOL.md                   Reverse-engineered LCD protocol notes
    install.sh                    One-command installer
    uninstall.sh                  Clean removal
    99-nzxt-kraken.rules          udev rules
    nzxt-kraken-keeper.service    systemd unit
```

### What it does

The loop ticks once a second, and each job runs on its own period, so a slow
fan write can never delay the LCD keepalive that keeps the stock screen away.

| Every | Job |
| --- | --- |
| 1s | Read CPU temp from `k10temp`; re-assert the LCD buffer (keepalive) |
| on change | Re-render and push a new frame when the reading moves &ge;1°C |
| 3s | Apply the fan duty from the curve |
| 6s | Push a frame regardless, so a missed keepalive can never lapse |
| 30s | Read device status (liquid temp, pump/fan RPM) |

### What makes it reliable

- **Double-buffered LCD** -- frames are written to the off-screen buffer and
  flipped in one atomic command, so the panel never displays a buffer that is
  being written to. A failed transfer is invisible instead of a flash of garbage.
- **Direct protocol on the hot path** -- 3 USB round trips per frame instead of
  liquidctl `set_screen()`'s ~24 (see [PROTOCOL.md](PROTOCOL.md))
- **Lightweight keepalive** -- one 64-byte command holds the firmware's ~10s
  revert timer off, instead of re-uploading 1.6 MB
- **In-memory frame encoding** -- nothing touches the filesystem; encoding is
  ~80x faster than the byte-at-a-time path and cached while the reading is flat
- **All device ops serialized** in a single thread -- no concurrent USB access
- **Stale report flushing** before every command that reads a reply
- **Automatic recovery** -- re-init, then `USBDEVFS_RESET`, then exit for systemd
- **systemd watchdog** -- systemd restarts the daemon if it hangs
- **Graceful degradation** -- fan control continues if the LCD is unavailable

---

## Quick Start

### Prerequisites

These are already present on most systems with liquidctl installed:

- Linux with systemd
- Python 3.10+
- [liquidctl](https://github.com/liquidctl/liquidctl) (`apt install liquidctl` or `pip install liquidctl`)
- [Pillow](https://python-pillow.org/) (`apt install python3-pil` or `pip install Pillow`)

Two compatibility gates worth checking before you install:

- **CPU sensor.** The fan curve reads the **`k10temp`** hwmon driver, which is
  AMD Ryzen. On Intel, change `read_cpu_temp()` in `keeper.py` to match
  `"coretemp"`. One line.
- **Panel size.** `LCD_SIZE` must match your model — see
  [Supported Devices](#supported-devices). It is 640 for the 2023 Elite.

### Running the tests

`test_keeper.py` exercises the whole LCD path against a fake device that models
the firmware's bucket allocation and its unsolicited status reports, so it runs
anywhere and never touches hardware:

```bash
sudo apt install python3-pytest      # or: pip install pytest
python3 -m pytest test_keeper.py -q
```

### Install

```bash
git clone https://github.com/fursman/nzxt-kraken-keeper.git
cd nzxt-kraken-keeper
sudo bash install.sh
```

The installer will:
1. Stop and disable the old services (`liquidctl`, `kraken-fan-curve`, `kraken-lcd`)
2. Blacklist the `nzxt_kraken3` kernel module
3. Install udev rules to disable USB autosuspend and set device permissions
4. Copy the daemon to `/opt/nzxt-kraken-keeper/`
5. Enable and start the systemd service

### Verify

```bash
# Check service status
systemctl status nzxt-kraken-keeper

# Watch live logs
journalctl -u nzxt-kraken-keeper -f
```

You should see output like:
```
14:31:30 INFO    connected: NZXT Kraken 2023 Elite (broken)
14:31:30 INFO    initialized: Firmware version 2.1.0, LCD Brightness 80%, ...
14:31:30 INFO    LCD: brightness 80%, orientation 0°
14:31:31 INFO    LCD double buffer ready (2 x 1601 KiB)
14:31:31 INFO    daemon ready
14:32:01 INFO    CPU 57.5°C  fan 43%  |  liquid 31.2°C  pump 1810 rpm  fan 804 rpm
```

Steady-state logging is one line every 30 seconds — frames and keepalives are
silent unless something refuses. `systemctl status` shows the live reading.

### Uninstall

```bash
sudo bash uninstall.sh
```

---

## Fan Curve

The default fan curve is tuned for quiet idle with aggressive ramp under load:

| CPU Temperature | Fan Duty |
|:----------------|:---------|
| &le; 50°C | 25% (near-silent) |
| 50 - 80°C | Linear ramp 25% &rarr; 100% |
| &ge; 80°C | 100% (full speed) |

**Pump:** Fixed at 100% (always).

To customize, edit the constants at the top of `keeper.py`:

```python
FAN_TEMP_LOW  = 50    # Temperature where ramp begins (°C)
FAN_TEMP_HIGH = 80    # Temperature where fan hits 100% (°C)
FAN_DUTY_MIN  = 25    # Minimum fan duty (%)
FAN_DUTY_MAX  = 100   # Maximum fan duty (%)
PUMP_DUTY     = 100   # Pump is always at this duty (%)
```

---

## LCD Gauge

The daemon renders a **640x640 circular dial** using Pillow:

- Dark theme with blue arc that fills proportionally to temperature
- Tick marks every 10°C with labels
- Needle indicator dot at current temperature
- Large digital readout with degree symbol
- "celsius" and "CPU" labels

Preview it without touching the hardware:

```bash
python3 keeper.py --preview gauge.png --temp 47
```

The frame is re-rendered only when the reading moves by &ge;1°C, and the encoded
buffer is cached in between, so a flat temperature costs nothing but a keepalive.

---

## How Recovery Works

The daemon has a multi-stage recovery system:

```
Normal operation
        |
        v
Three consecutive cycles throw
  (a refused command, a failed transfer, a USB timeout)
        |
        v
Re-initialize device (up to 3 attempts with backoff)
        |
   Still failing?
        |
        v
USB device reset via USBDEVFS_RESET ioctl
        |
   Still failing?
        |
        v
Exit with error code -- systemd restarts the service
        (up to 10 restarts per 5 minutes before giving up)
```

A single hiccup is not a fault: the counter resets on any clean cycle, so
recovery needs three in a row. The panel does revert to the stock screen while
recovery runs, since the connection is torn down — the first cycle afterwards
pushes a fresh frame.

---

## Supported Devices

| Device | USB ID | Panel | Status |
|--------|--------|-------|--------|
| NZXT Kraken 2023 Elite | `1e71:300c` | 640x640 | Tested, working |
| NZXT Kraken 2024 Elite RGB | `1e71:3012` | 640x640 | Untested, same geometry |
| NZXT Kraken 2023 | `1e71:300e` | 240x240 | Needs `LCD_SIZE = 240` |
| NZXT Kraken 2024 Plus | `1e71:3014` | 240x240 | Needs `LCD_SIZE = 240` |
| NZXT Kraken Z53/Z63/Z73 | `1e71:3008` | 320x320 | Needs `LCD_SIZE = 320` |

`LCD_SIZE` in `keeper.py` must match the panel, since the frame is uploaded as
raw uncompressed pixels and its size determines the bucket allocation. The
gauge geometry constants below it are tuned for 640x640 and would need scaling
for the smaller panels.

Note that on `300e` with firmware 2.x, liquidctl uses a different upload path
(RGB565 pixels through a framebuffer command rather than buckets), so that
model likely needs more than a size change. PRs welcome.

### CPU Temperature Source

The daemon reads from the **`k10temp`** hwmon driver (AMD Ryzen). For Intel CPUs, edit `read_cpu_temp()` in `keeper.py` to match on `"coretemp"` instead of `"k10temp"`.

---

## Troubleshooting

### LCD shows the default liquid temperature

The firmware reverts the panel about ten seconds after the last display
command, so seeing the stock screen means the keepalive is not landing:

```bash
journalctl -u nzxt-kraken-keeper --since '1 min ago' | grep -iE 'lcd|bucket|cycle failed'
```

If the keepalive is being refused but full frames still work, shorten
`LCD_REFRESH_INTERVAL` in `keeper.py` — at 6s it already re-pushes a frame well
inside the revert window, so the display stays up either way.

### LCD flickers or briefly shows garbage

This should not happen — frames go to the off-screen buffer and are flipped
atomically. If it does, the double buffer is probably not being set up; look
for `LCD double buffer ready` at startup. Without it, `lcd_ready` stays false
and nothing is drawn at all.

### Watching the protocol

`--verbose` logs every USB exchange, which is the fastest way to see which
command is being refused:

```bash
sudo systemctl stop nzxt-kraken-keeper
sudo python3 /opt/nzxt-kraken-keeper/keeper.py --verbose
```

### "Resource busy" errors

Another process is using the device. Make sure the old services are stopped:

```bash
sudo systemctl stop liquidctl kraken-fan-curve kraken-lcd
sudo systemctl disable liquidctl kraken-fan-curve kraken-lcd
```

### Device not found

Check that the device is connected and the kernel module is blacklisted:

```bash
lsusb | grep 1e71
lsmod | grep nzxt    # Should show nothing
cat /etc/modprobe.d/nzxt-blacklist.conf
```

### Service won't start

Check permissions on the hidraw device:

```bash
ls -la /dev/hidraw*
# Should show mode 0666 if udev rules are installed
```

---

## Technical Details

### Why not just use liquidctl's built-in fan profiles?

The Kraken 2023 Elite's firmware fan profiles are based on **liquid temperature**, not CPU temperature. Liquid temp lags behind CPU temp by 30-60 seconds, which means the fans don't ramp up until well after a thermal spike. This daemon reads CPU temp directly from the kernel's hwmon interface and applies fan speeds in real time.

### Why blacklist nzxt_kraken3?

The `nzxt_kraken3` kernel module provides hwmon integration but competes with liquidctl for exclusive access to the HID interface. Since liquidctl provides strictly more functionality (fan control + LCD + initialization), we blacklist the kernel driver.

### Why not liquidctl's `set_screen()`?

Because it is built for one-shot CLI use, and a daemon calls it thousands of
times a day. Every call re-queries all sixteen firmware image buckets, picks a
free one, deletes it, re-allocates it, uploads 1.6 MB of raw pixels and then
switches the display to it — about 24 USB round trips, plus reading and
decoding the image back off disk.

Two things follow from that, and both are visible:

- It takes roughly 400 ms, which races the firmware's ~10s revert timer
  whenever a retry pushes a cycle long.
- It picks a *different* bucket each time and switches to it, so the panel is
  pointed at memory that is actively being written. That is the flicker.

`keeper.py` allocates two buckets once at startup and alternates between them:
the frame is written to whichever one is off screen, then a single command
flips the display to it. The panel is never pointed at a buffer being written,
and a failed transfer leaves the visible frame untouched.

Between frames, one 64-byte command re-selects the bucket already on screen.
That resets the firmware's revert timer, is visually a no-op, and costs one
round trip instead of 1.6 MB.

The protocol is documented in [PROTOCOL.md](PROTOCOL.md).

### Measured effect

| | liquidctl `set_screen()` | `keeper.py` |
| --- | --- | --- |
| USB round trips per frame | ~24 | 3 |
| USB round trips per keepalive | ~24 (full re-upload) | 1 |
| Pixel encoding | ~109 ms | ~1.3 ms (0 ms cached) |
| Filesystem I/O per frame | PNG write + read | none |
| Panel during upload | being overwritten | previous frame |

---

## License

[MIT](LICENSE)
