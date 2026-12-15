# Home LAN Radar (`lan_radar`)

Privacy-first home network presence tracker for **ByteSloth v2.0**.

- **Dormant by default:** If you do not install the optional host probe below, `/app/radar/snapshot.json` will not exist and this plugin will stay **100% silent** (zero errors, zero e-ink takeover).
- **Zero container escape surface:** ByteSloth stays strictly inside Docker bridge networking with **zero** extra Linux capabilities (`NET_RAW`, `NET_ADMIN`, and `network_mode: host` are **not** needed).
- **Least-privilege host probe:** Runs on the Raspberry Pi host as a dedicated unprivileged system user (`sloth-radar`, no login shell, no sudo) under a hardened `systemd` timer with **empty `CapabilityBoundingSet=`**, `ProtectSystem=strict`, `ProtectHome=yes`, and write access restricted exclusively to `/var/lib/bytesloth-radar`.
- **One-way read-only mount:** Docker mounts `/var/lib/bytesloth-radar:/app/radar:ro` so the container can read `snapshot.json` and never write back to the host drop directory.

---

## How It Works

1. Every 60 seconds, `sloth_lan_probe.py` sends harmless 1-byte unprivileged UDP packets across your local `/24` subnet so the Linux kernel refreshes `/proc/net/arp`, reads `/proc/net/arp` + reverse DNS, and atomically writes `/var/lib/bytesloth-radar/snapshot.json`.
2. On the **first valid snapshot**, `lan_radar` quietly seeds all currently connected devices as **Known Devices** (no day-1 newcomer spam).
3. After that:
   - **Newcomer:** An unfamiliar MAC address triggers an immediate **Newcomer** alert on the e-ink screen (`NEW: <device>`).
   - **Friend Arrived:** Any device you moved to the **Tracked Friends** panel in the Admin Dashboard triggers an immediate **Welcome Home** greeting (`HOME: <name>`).
   - **Friend Left:** Once all devices under a friend's name are unseen longer than the grace period (default `12 min`, preventing false alarms from sleeping phones), ByteSloth says **See You Later** (`BYE: <name>`).
   - **Multi-device grouping:** Assign the same friend name (e.g. `Sergei`) to multiple devices (phone + laptop) and ByteSloth treats them as one person.

---

## Host Setup on Raspberry Pi (Optional)

1. Install this plugin from the **Plugin Hub** in your ByteSloth Admin Dashboard (`plugins/lan_radar/`).
2. Ensure `docker-compose.pi.yml` includes the read-only drop-box mount (included in ByteSloth core):
   ```yaml
   volumes:
     - /var/lib/bytesloth-radar:/app/radar:ro
   ```
3. On your Raspberry Pi host, run the least-privilege installer from the `bytesloth` directory:
   ```bash
   sudo bash plugins/lan_radar/scripts/install_host_probe.sh
   ```
4. Open the **Home Radar** tab in your ByteSloth Admin Dashboard (`http://<pi-ip>:8080`):
   - Wait ~60s (or refresh) to see **Currently on Network** populate in the left panel.
   - Click **Follow as Friend ->** on chosen devices (e.g., `Sergei's iPhone`) to move them to the **Tracked Friends** panel on the right.

### Phone Private Wi-Fi Address Tip
Modern iPhones (iOS 18+) default to **Fixed** Private Wi-Fi Address per home SSID, which keeps the MAC address stable on your home Wi-Fi. If a phone is set to **Rotating**, switch your home Wi-Fi network setting to **Fixed** so ByteSloth recognizes it consistently.

---

## Uninstall Host Probe

```bash
sudo bash plugins/lan_radar/scripts/uninstall_host_probe.sh
```
Once removed, `lan_radar` automatically goes dormant.
