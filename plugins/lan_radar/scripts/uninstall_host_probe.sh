#!/usr/bin/env bash
# Cleanly uninstalls the ByteSloth Home LAN Radar host systemd probe.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

systemctl disable --now sloth-lan-probe.timer 2>/dev/null || true
systemctl stop sloth-lan-probe.service 2>/dev/null || true
rm -f /etc/systemd/system/sloth-lan-probe.timer /etc/systemd/system/sloth-lan-probe.service
systemctl daemon-reload
rm -rf /usr/local/lib/bytesloth-radar
rm -f /var/lib/bytesloth-radar/snapshot.json

echo "ByteSloth LAN host probe removed. The lan_radar plugin will now stay dormant."
