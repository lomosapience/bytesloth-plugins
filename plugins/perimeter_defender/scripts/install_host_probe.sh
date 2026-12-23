#!/usr/bin/env bash
# Least-privilege host installer for ByteSloth Home Perimeter Defender (`perimeter_defender`).
# Creates a dedicated unprivileged `sloth-guard` system user with zero login shell,
# zero sudo, zero Linux capabilities, and write access ONLY to `/var/lib/bytesloth-guard`.
# Does NOT auto-install packages; guides the user if `nmap` is missing.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

if ! command -v nmap >/dev/null 2>&1; then
  echo "ERROR: 'nmap' is not installed on this host." >&2
  echo "" >&2
  echo "Install nmap first, then re-run this script:" >&2
  echo "  sudo apt-get update && sudo apt-get install -y nmap" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Locate ByteSloth's root directory whether installed under plugins/ or data/plugins/
DEFAULT_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
if [[ "$(basename "${DEFAULT_ROOT}")" == "data" ]]; then
  DEFAULT_ROOT="$(cd "${DEFAULT_ROOT}/.." && pwd)"
fi
BYTESLOTH_DIR="${BYTESLOTH_DIR:-${DEFAULT_ROOT}}"
CONTROL_DIR="${BYTESLOTH_DIR}/data/guard_control"

echo "[1/5] Creating dedicated unprivileged system user 'sloth-guard'..."
if ! id -u sloth-guard >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin sloth-guard
fi

echo "[2/5] Installing read-only audit script to /usr/local/lib/bytesloth-guard/..."
install -d -m 0755 -o root -g root /usr/local/lib/bytesloth-guard
install -m 0644 -o root -g root "${SCRIPT_DIR}/sloth_perimeter_audit.py" /usr/local/lib/bytesloth-guard/sloth_perimeter_audit.py

echo "[3/5] Preparing isolated drop directory /var/lib/bytesloth-guard/ & read-only control mountpoints..."
install -d -m 0755 -o sloth-guard -g sloth-guard /var/lib/bytesloth-guard
install -d -m 0755 -o root -g root /var/lib/bytesloth-guard/control
install -d -m 0755 -o root -g root /var/lib/bytesloth-guard/radar
chown sloth-guard:sloth-guard /var/lib/bytesloth-guard

# Prepare ByteSloth's dedicated guard_control folder (container writes policy.json; sloth-guard reads it :ro)
mkdir -p "${CONTROL_DIR}"
chmod 0755 "${CONTROL_DIR}"
if [[ ! -f "${CONTROL_DIR}/policy.json" ]]; then
  cat > "${CONTROL_DIR}/policy.json" <<'EOF'
{
  "version": 2,
  "scan_enabled": false,
  "targets": []
}
EOF
  chmod 0644 "${CONTROL_DIR}/policy.json"
fi

echo "[4/5] Installing hardened daily systemd service & 03:30 timer..."
sed "s|__BYTESLOTH_CONTROL_DIR__|${CONTROL_DIR}|g" "${SCRIPT_DIR}/sloth-guard.service" > /etc/systemd/system/sloth-guard.service
chmod 0644 /etc/systemd/system/sloth-guard.service
chown root:root /etc/systemd/system/sloth-guard.service
install -m 0644 -o root -g root "${SCRIPT_DIR}/sloth-guard.timer" /etc/systemd/system/sloth-guard.timer

echo "[5/5] Enabling daily 03:30 timer (safe-by-default: kill switch starts PAUSED)..."
systemctl daemon-reload
systemctl enable --now sloth-guard.timer

echo ""
echo "Done! Daily 03:30 audit timer is enabled, and the Kill Switch starts PAUSED."
echo "Next steps in the ByteSloth Admin Dashboard:"
echo "  1. Open Home Radar and click 'Add to Scan' on devices to audit (or use '+ Add Target' in Perimeter Guard)."
echo "  2. Open Perimeter Guard and click 'Enable Nmap Scans' to arm the kill switch."
echo "  3. Optionally run your first audit immediately:"
echo "       sudo systemctl start sloth-guard.service"
echo "  4. Check timer status anytime:"
echo "       systemctl status sloth-guard.timer"
