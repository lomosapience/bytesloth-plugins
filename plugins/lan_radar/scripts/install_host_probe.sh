#!/usr/bin/env bash
# Least-privilege host installer for ByteSloth Home LAN Radar (`lan_radar`).
# Creates a dedicated unprivileged `sloth-radar` system user with zero login shell,
# zero sudo, zero Linux capabilities, and write access ONLY to `/var/lib/bytesloth-radar`.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "[1/5] Creating dedicated unprivileged system user 'sloth-radar'..."
if ! id -u sloth-radar >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin sloth-radar
fi

echo "[2/5] Installing read-only probe script to /usr/local/lib/bytesloth-radar/..."
install -d -m 0755 -o root -g root /usr/local/lib/bytesloth-radar
install -m 0644 -o root -g root "${SCRIPT_DIR}/sloth_lan_probe.py" /usr/local/lib/bytesloth-radar/sloth_lan_probe.py

echo "[3/5] Preparing isolated drop directory /var/lib/bytesloth-radar/..."
install -d -m 0755 -o sloth-radar -g sloth-radar /var/lib/bytesloth-radar
chown -R sloth-radar:sloth-radar /var/lib/bytesloth-radar

echo "[4/5] Installing hardened systemd service & 60s timer..."
install -m 0644 -o root -g root "${SCRIPT_DIR}/sloth-lan-probe.service" /etc/systemd/system/sloth-lan-probe.service
install -m 0644 -o root -g root "${SCRIPT_DIR}/sloth-lan-probe.timer" /etc/systemd/system/sloth-lan-probe.timer

echo "[5/5] Enabling timer and running initial unprivileged scan..."
systemctl daemon-reload
systemctl enable --now sloth-lan-probe.timer
systemctl start sloth-lan-probe.service

echo ""
echo "Done! Snapshot written to /var/lib/bytesloth-radar/snapshot.json:"
ls -la /var/lib/bytesloth-radar/snapshot.json
echo "Check timer status anytime with: systemctl status sloth-lan-probe.timer"
