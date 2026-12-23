# Home Perimeter Defender (`perimeter_defender`)

Daily defensive home-network security auditor for ByteSloth, powered by an unprivileged, zero-capability host `nmap` probe.

## Security Architecture (Zero Container Escape Surface)

- **Docker container stays isolated:** bridge networking only, zero `cap_add`, zero `network_mode: host`, and no `nmap` binary inside Docker.
- **Dedicated host user (`sloth-guard`):** runs once daily at `03:30` under systemd with `CapabilityBoundingSet=`, `AmbientCapabilities=`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, and `ProtectHome=tmpfs`.
- **One-way drop-box:** `sloth-guard` writes **only** to `/var/lib/bytesloth-guard/report.json`, mounted read-only (`/app/guard:ro`) into ByteSloth.
- **Read-only policy bind:** `sloth-guard` reads **only** `data/guard_control/policy.json` (kill switch + opt-in target allowlist) via `BindReadOnlyPaths`.
- **Safe-by-default Kill Switch & Allowlist:** `scan_enabled` starts `false` (**PAUSED**) with `targets: []`. Until you add at least one target device and arm scans in the **Perimeter Guard** tab, the timer exits immediately with `0` packets sent.
- **Strict RFC1918 & passive NSE only:** refuses public/non-private IPs, scans ONLY opted-in target IPs using unprivileged TCP connect (`-sT -sV --version-light --top-ports 100`) and non-intrusive scripts (`ssl-cert`, `upnp-info`, `http-title`, `smb-security-mode`, `ssh2-enum-algos`, `ftp-anon`). Zero brute-force or exploitation.

## Setup on Raspberry Pi

1. **Ensure the read-only mount exists in `docker-compose.pi.yml`:**
   ```yaml
   volumes:
     - /var/lib/bytesloth-guard:/app/guard:ro
   ```
2. **Select target devices to scan:**
   Open **Home Radar** and click **Add to Scan** on chosen devices (or add private IPs directly via **+ Add Target** in **Perimeter Guard**). Targets resolve dynamically by MAC->IP lookup with stored-IP fallback.
3. **Install `nmap` on the Raspberry Pi host:**
   ```bash
   sudo apt-get update && sudo apt-get install -y nmap
   ```
4. **Install or update the hardened daily systemd probe:**
   ```bash
   cd ~/bytesloth && sudo bash data/plugins/perimeter_defender/scripts/install_host_probe.sh
   ```
5. **Arm the Kill Switch in the Admin Dashboard:**
   Open the **Perimeter Guard** tab and click **Enable Nmap Scans**.
6. **Optional — trigger your first audit right away:**
   ```bash
   sudo systemctl start sloth-guard.service
   ```

## Pausing or Uninstalling

- **Instant Pause:** Click **Kill Switch: Pause Scans** at the top of the **Perimeter Guard** tab.
- **Full Uninstall:**
  ```bash
  sudo bash ~/bytesloth/data/plugins/perimeter_defender/scripts/uninstall_host_probe.sh
  ```
