# nzxt-kraken-keeper

A single, bomb-proof daemon for the NZXT Kraken 2023 Elite on Linux. Replaces
the fragile trio of `liquidctl.service` + `kraken-fan-curve.service` +
`kraken-lcd.service` with one process that serialises all USB device access.

## Why?

The Kraken 2023 Elite (`1e71:300c`) is marked "(broken)" by liquidctl and is
extremely sensitive to concurrent USB access. Running three separate services
that all talk to the same HID device causes lockups, LCD flicker, and
spontaneous reversion to defaults.

This daemon:

- **Serialises all device access** in a single thread — no concurrent USB ops
- **Uses the liquidctl Python API** directly — no subprocess overhead
- **Retries with backoff** on every device operation
- **Re-initialises automatically** when health checks fail
- **USB-resets as last resort** when re-init doesn't work
- **Pets the systemd watchdog** so systemd restarts it if it hangs
- **Includes udev rules** to disable USB autosuspend
- **Blacklists `nzxt_kraken3`** kernel module to prevent driver conflicts

## What it does

Every 3 seconds:
1. Reads CPU temperature from `k10temp` hwmon (no USB needed)
2. Computes fan duty from a curve (25% idle, linear ramp 50–80°C, 100% above 80°C)
3. Applies fan speed via liquidctl API
4. If temp changed ≥1°C, renders a gauge image with Pillow and uploads to the LCD
5. Every 30s, runs a health check — recovers automatically on failure

## Install

```bash
git clone https://github.com/fursman/nzxt-kraken-keeper.git
cd nzxt-kraken-keeper
sudo bash install.sh
```

### Prerequisites

Already present on most liquidctl setups:
- Python 3.10+
- `liquidctl` (apt or pip)
- `python3-pil` / `Pillow`

## Uninstall

```bash
sudo bash uninstall.sh
```

## Verify

```bash
systemctl status nzxt-kraken-keeper
journalctl -u nzxt-kraken-keeper -f
```

## Fan curve

| CPU temp | Fan duty |
|----------|----------|
| ≤ 50°C   | 25%      |
| 50–80°C  | linear ramp 25→100% |
| ≥ 80°C   | 100%     |

Pump: fixed 100%.

## LCD gauge

640×640 circular dial rendered with Pillow — blue theme, tick marks every 10°C,
animated needle, digital readout. Only re-uploaded when the rounded temperature
actually changes.

## License

MIT
