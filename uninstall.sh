#!/bin/bash
set -euo pipefail

INSTALL_DIR="/opt/nzxt-kraken-keeper"
SERVICE_NAME="nzxt-kraken-keeper"

echo "=== NZXT Kraken Keeper — uninstaller ==="

if [ "$(id -u)" -ne 0 ]; then
    echo "Error: run as root (sudo $0)"
    exit 1
fi

# 1. Stop and disable the service
echo "--- Stopping ${SERVICE_NAME} ---"
if systemctl is-active --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
    systemctl stop "${SERVICE_NAME}.service"
fi
if systemctl is-enabled --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
    systemctl disable "${SERVICE_NAME}.service"
fi
rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload

# 2. Remove daemon files
echo "--- Removing ${INSTALL_DIR} ---"
rm -rf "${INSTALL_DIR}"

# 3. Remove udev rules
echo "--- Removing udev rules ---"
rm -f /etc/udev/rules.d/99-nzxt-kraken.rules
udevadm control --reload-rules

# 4. Remove kernel module blacklist
echo "--- Removing kernel module blacklist ---"
rm -f /etc/modprobe.d/nzxt-blacklist.conf

# 5. Clean up temp files
rm -f /tmp/kraken_gauge.png

echo ""
echo "=== Uninstall complete ==="
echo "Old services (liquidctl, kraken-fan-curve, kraken-lcd) are still disabled."
echo "Re-enable them manually if desired:"
echo "  sudo systemctl enable --now liquidctl kraken-fan-curve kraken-lcd"
