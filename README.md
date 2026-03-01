# nzxt-kraken-keeper

**A single, bomb-proof Linux daemon for the NZXT Kraken 2023 Elite.**

Replaces the fragile trio of `liquidctl.service` + `kraken-fan-curve.service` + `kraken-lcd.service` with one unified process that serializes all USB device access, manages fan curves, and drives the LCD display.

<p align="center">
  <img src="docs/gauge_preview.png" alt="LCD gauge showing CPU temperature" width="320">
  <br>
  <em>Custom CPU temperature gauge rendered live on the Kraken's 640x640 LCD</em>
</p>

---

## The Problem

The NZXT Kraken 2023 Elite (`1e71:300c`) is marked **"(broken)"** by liquidctl. On Linux, the typical setup uses three separate services that all fight over the same USB HID device:

| Service | Role | Problem |
|---------|------|---------|
| `liquidctl.service` | One-shot init + default LCD | Runs at boot only, no recovery |
| `kraken-fan-curve.service` | Bash loop writing to hwmon | Concurrent USB access with LCD service |
| `kraken-lcd.service` | Python script calling liquidctl CLI | Concurrent USB access with fan service |

The result: **USB lockups, LCD flicker, blank screens, and spontaneous reversion to defaults.** The device needs to be power-cycled to recover, and even then it may break again within minutes.

Additional issues:
- No **udev rules** to prevent USB autosuspend (the device drops off the bus)
- No **kernel module blacklist** (`nzxt_kraken3` hwmon driver fights liquidctl for the HID interface)
- No **watchdog or recovery** when things go wrong

## The Solution

One daemon. One process. One USB connection. Everything serialized.

```
nzxt-kraken-keeper
    keeper.py                     Main daemon
    install.sh                    One-command installer
    uninstall.sh                  Clean removal
    99-nzxt-kraken.rules          udev rules
    nzxt-kraken-keeper.service    systemd unit
```

### What it does every 3 seconds:

1. Reads CPU temperature from `k10temp` hwmon (no USB needed)
2. Computes fan duty from a configurable curve
3. Applies fan + pump speed via the liquidctl Python API
4. Renders a gauge image with Pillow and uploads it to the LCD
5. Pets the systemd watchdog to prove it's alive

### What makes it reliable:

- **All device ops serialized** in a single thread -- no concurrent USB access
- **liquidctl Python API** -- direct `import`, no subprocess overhead
- **Retry with backoff** on every device operation (3 attempts, exponential)
- **Automatic re-initialization** when health checks fail (every 30s)
- **USB device reset** as last resort via `USBDEVFS_RESET` ioctl
- **systemd watchdog** (`WatchdogSec=120`) -- systemd restarts the daemon if it hangs
- **Stale report flushing** before LCD uploads (critical workaround for the "broken" device)
- **Continuous LCD re-upload** to prevent the firmware's ~10s revert-to-default timer
- **Graceful degradation** -- fan control continues even if LCD fails, and vice versa

---

## Quick Start

### Prerequisites

These are already present on most systems with liquidctl installed:

- Python 3.10+
- [liquidctl](https://github.com/liquidctl/liquidctl) (`apt install liquidctl` or `pip install liquidctl`)
- [Pillow](https://python-pillow.org/) (`apt install python3-pil` or `pip install Pillow`)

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
14:31:31 INFO    LCD gauge uploaded
14:31:31 INFO    CPU 57.5°C  fan 43%
14:31:35 INFO    LCD gauge uploaded
14:31:35 INFO    CPU 57.2°C  fan 43%
```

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

The daemon renders a **640x640 circular dial** using Pillow and uploads it to the Kraken's LCD every 3 seconds:

- Dark theme with blue arc that fills proportionally to temperature
- Tick marks every 10°C with labels
- Needle indicator dot at current temperature
- Large digital readout with degree symbol
- "celsius" and "CPU" labels

The image is only **re-rendered** when the temperature changes by &ge;1°C (to save CPU), but it is **re-uploaded** every cycle because the Kraken 2023 Elite firmware reverts to its default liquid-temperature display after approximately 10 seconds of inactivity.

---

## How Recovery Works

The daemon has a multi-stage recovery system:

```
Normal operation
        |
        v
Health check fails (every 30s)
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

---

## Supported Devices

| Device | USB ID | Status |
|--------|--------|--------|
| NZXT Kraken 2023 Elite | `1e71:300c` | Tested, working |
| NZXT Kraken 2023 Elite (other variants) | `1e71:300e` | Should work (same driver) |

Other Kraken Z/X models using the `KrakenZ3` driver in liquidctl may also work but are untested. PRs welcome.

### CPU Temperature Source

The daemon reads from the **`k10temp`** hwmon driver (AMD Ryzen). For Intel CPUs, edit `read_cpu_temp()` in `keeper.py` to match on `"coretemp"` instead of `"k10temp"`.

---

## Troubleshooting

### LCD shows default liquid temperature

The Kraken 2023 Elite firmware reverts the LCD after ~10 seconds. If you see this, the daemon's LCD upload is failing. Check:

```bash
journalctl -u nzxt-kraken-keeper --since '1 min ago' | grep -i lcd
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

### Why re-upload every 3 seconds?

The Kraken 2023 Elite firmware (v2.1.0) has an undocumented behavior where it reverts the LCD to its built-in liquid-temperature display after approximately 10 seconds without a new `set_screen` command. Re-uploading every 3 seconds keeps the custom gauge persistent. The image is cached in memory and only re-rendered when the temperature actually changes.

---

## License

[MIT](LICENSE)
