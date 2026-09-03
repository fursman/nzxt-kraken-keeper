#!/bin/bash
set -euo pipefail

INSTALL_DIR="/opt/nzxt-kraken-keeper"
SERVICE_NAME="nzxt-kraken-keeper"
OLD_SERVICES="liquidctl kraken-fan-curve kraken-lcd"

echo "=== NZXT Kraken Keeper — installer ==="

# Must run as root
if [ "$(id -u)" -ne 0 ]; then
    echo "Error: run as root (sudo $0)"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# 1. Stop and disable old services
echo "--- Stopping old services ---"
for svc in $OLD_SERVICES; do
    if systemctl is-active --quiet "${svc}.service" 2>/dev/null; then
        systemctl stop "${svc}.service" || true
        echo "  stopped ${svc}"
    fi
    if systemctl is-enabled --quiet "${svc}.service" 2>/dev/null; then
        systemctl disable "${svc}.service" || true
        echo "  disabled ${svc}"
    fi
done

# 2. Blacklist nzxt_kraken3 kernel module
echo "--- Blacklisting nzxt_kraken3 kernel module ---"
cat > /etc/modprobe.d/nzxt-blacklist.conf <<'MODPROBE'
# Prevent nzxt_kraken3 hwmon driver from competing with liquidctl
blacklist nzxt_kraken3
MODPROBE
if lsmod | grep -q nzxt_kraken3; then
    rmmod nzxt_kraken3 2>/dev/null || true
    echo "  unloaded nzxt_kraken3"
fi

# 3. Install udev rules
echo "--- Installing udev rules ---"
cp "${SCRIPT_DIR}/99-nzxt-kraken.rules" /etc/udev/rules.d/
udevadm control --reload-rules
udevadm trigger --subsystem-match=usb --attr-match=idVendor=1e71
echo "  udev rules installed and triggered"

# 4. Install daemon files
echo "--- Installing daemon to ${INSTALL_DIR} ---"
mkdir -p "${INSTALL_DIR}"
cp "${SCRIPT_DIR}/keeper.py" "${INSTALL_DIR}/"
chmod 755 "${INSTALL_DIR}/keeper.py"
# Frames are encoded in memory now; drop the scratch file older versions left.
rm -f "${INSTALL_DIR}/.gauge.png"

# 5. Install and enable systemd service
echo "--- Installing systemd service ---"
cp "${SCRIPT_DIR}/nzxt-kraken-keeper.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"

# 6. Start the service
# restart, not start: `start` is a no-op when the unit is already running, so
# on an upgrade the new keeper.py lands on disk and the OLD process keeps
# serving from memory. That looks exactly like a successful install -- same
# active state, no errors, and a log still showing the previous version's
# messages -- which is how it was first missed.
echo "--- Starting ${SERVICE_NAME} ---"
systemctl restart "${SERVICE_NAME}.service"

echo ""
echo "=== Installation complete ==="
echo "Check status: systemctl status ${SERVICE_NAME}"
echo "View logs:    journalctl -u ${SERVICE_NAME} -f"
