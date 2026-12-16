#!/usr/bin/env bash
# Cleanly uninstalls the ByteSloth Home Perimeter Defender host systemd probe.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

systemctl disable --now sloth-guard.timer 2>/dev/null || true
systemctl stop sloth-guard.service 2>/dev/null || true
rm -f /etc/systemd/system/sloth-guard.timer /etc/systemd/system/sloth-guard.service
systemctl daemon-reload
rm -rf /usr/local/lib/bytesloth-guard
rm -f /var/lib/bytesloth-guard/report.json

echo "ByteSloth Perimeter Guard host probe removed. The perimeter_defender plugin will now stay dormant."
