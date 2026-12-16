"""Home LAN Radar plugin — least-privilege read-only network presence & friend tracker.

Reads a strictly validated read-only JSON snapshot written by an unprivileged,
zero-capability host probe (`scripts/sloth_lan_probe.py` via systemd timer).
If the snapshot file is absent or stale, this plugin stays completely dormant (`None`).
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

MAX_SNAPSHOT_BYTES = 256 * 1024
MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
ZERO_MAC = "00:00:00:00:00:00"
BROADCAST_MAC = "ff:ff:ff:ff:ff:ff"
ONLINE_DISPLAY_WINDOW_SECONDS = 180

# Compact OUI prefix table (first 3 octets uppercase) for common home/mobile/IoT devices.
OUI_VENDORS: dict[str, str] = {
    # Apple
    "00:03:93": "Apple", "00:17:F2": "Apple", "00:1B:63": "Apple", "00:25:00": "Apple",
    "14:10:9F": "Apple", "28:CF:E9": "Apple", "3C:07:54": "Apple", "40:6C:8F": "Apple",
    "54:26:96": "Apple", "60:03:08": "Apple", "68:5B:35": "Apple", "70:56:81": "Apple",
    "7C:D1:C3": "Apple", "88:63:DF": "Apple", "98:01:A7": "Apple", "A4:5E:60": "Apple",
    "AC:BC:32": "Apple", "B8:E8:56": "Apple", "C8:2A:14": "Apple", "D0:03:4B": "Apple",
    "DC:2B:2A": "Apple", "E0:AC:CB": "Apple", "F0:18:98": "Apple", "F4:5C:89": "Apple",
    # Raspberry Pi
    "28:CD:C1": "Raspberry Pi", "2C:CF:67": "Raspberry Pi", "B8:27:EB": "Raspberry Pi",
    "D8:3A:DD": "Raspberry Pi", "DC:A6:32": "Raspberry Pi", "E4:5F:01": "Raspberry Pi",
    # Samsung
    "00:12:47": "Samsung", "00:16:32": "Samsung", "14:49:E0": "Samsung", "24:4B:81": "Samsung",
    "34:23:BA": "Samsung", "50:01:BB": "Samsung", "60:6B:BD": "Samsung", "78:47:1D": "Samsung",
    "8C:77:12": "Samsung", "A0:82:1F": "Samsung", "BC:14:85": "Samsung", "CC:07:AB": "Samsung",
    "D0:22:BE": "Samsung", "E4:7C:F9": "Samsung", "F0:25:B7": "Samsung",
    # Google / Nest
    "18:B4:30": "Nest", "3C:5A:B4": "Google", "54:60:09": "Google", "6C:AD:F8": "Google",
    "94:EB:2C": "Google", "A4:77:33": "Google", "D8:6C:63": "Google", "F4:F5:D8": "Google",
    # Espressif / Smart Home IoT
    "24:0A:C4": "Espressif", "30:AE:A4": "Espressif", "5C:CF:7F": "Espressif",
    "84:CC:A8": "Espressif", "A4:CF:12": "Espressif", "CC:50:E3": "Espressif",
    "EC:FA:BC": "Espressif", "00:17:88": "Philips Hue", "EC:B5:FA": "Philips Hue",
    "00:0E:58": "Sonos", "34:7E:5C": "Sonos", "5C:AA:FD": "Sonos", "78:28:CA": "Sonos",
    "B8:E9:37": "Sonos", "48:A6:B8": "Sonos",
    # Routers & Networking
    "00:1D:0F": "TP-Link", "50:C7:BF": "TP-Link", "60:E3:27": "TP-Link", "98:DA:C4": "TP-Link",
    "B0:BE:76": "TP-Link", "00:15:6D": "Ubiquiti", "04:18:D6": "Ubiquiti", "18:E8:29": "Ubiquiti",
    "24:5A:4C": "Ubiquiti", "44:D9:E7": "Ubiquiti", "74:83:C2": "Ubiquiti", "80:2A:A8": "Ubiquiti",
    "F0:9F:C2": "Ubiquiti", "04:92:26": "ASUS", "1C:87:2C": "ASUS", "2C:FD:A1": "ASUS",
    "38:D5:47": "ASUS", "00:1B:2F": "Netgear", "20:E5:2A": "Netgear", "A0:21:B7": "Netgear",
    # TVs / Consoles / Computers
    "00:1E:75": "LG", "10:68:3F": "LG", "34:4D:F7": "LG", "64:99:5D": "LG", "A8:23:FE": "LG",
    "00:1A:80": "Sony", "04:5D:4B": "Sony", "28:0D:FC": "Sony", "70:9E:29": "Sony",
    "00:19:FD": "Nintendo", "40:F4:07": "Nintendo", "98:B6:E9": "Nintendo",
    "00:11:32": "Synology", "90:09:D0": "Synology",
    "28:18:78": "Microsoft", "7C:1E:52": "Microsoft", "00:50:56": "VMware",
    "00:1B:21": "Intel", "3C:A9:F4": "Intel", "8C:8D:28": "Intel", "A4:4C:C8": "Dell",
    "18:03:73": "Dell", "3C:D9:2B": "HP", "00:21:CC": "Lenovo", "28:D2:44": "Lenovo",
    "04:D3:B0": "Xiaomi", "28:6C:07": "Xiaomi", "64:09:80": "Xiaomi", "78:11:DC": "Xiaomi",
    "00:FC:8B": "Amazon", "34:D2:70": "Amazon", "44:65:0D": "Amazon", "74:C2:46": "Amazon",
}


def normalize_mac(raw: str) -> str | None:
    """Normalize MAC address to lowercase colon-separated format, or None if invalid."""
    cleaned = str(raw or "").strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) == 6:
        cleaned = ":".join(p.zfill(2) for p in parts)
    if not MAC_RE.match(cleaned) or cleaned in {ZERO_MAC, BROADCAST_MAC}:
        return None
    return cleaned


def lookup_vendor(mac: str) -> str:
    """Return a short hardware vendor name or 'Private Wi-Fi' for locally administered MACs."""
    norm = normalize_mac(mac)
    if not norm:
        return "Unknown"
    prefix = norm[:8].upper()
    if prefix in OUI_VENDORS:
        return OUI_VENDORS[prefix]
    first_octet = int(norm.split(":")[0], 16)
    if first_octet & 0x02:
        return "Private Wi-Fi"
    return "Unknown"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return cleaned or "friend"


def _short_device_label(device: dict[str, Any]) -> str:
    hostname = str(device.get("hostname") or "").strip()
    vendor = str(device.get("vendor") or "").strip()
    ip = str(device.get("ip") or "").strip()
    if hostname:
        return sanitize_caption(hostname, max_length=28)
    if vendor and vendor != "Unknown":
        last_octet = ip.rsplit(".", 1)[-1] if "." in ip else ip
        return sanitize_caption(f"{vendor} .{last_octet}" if last_octet else vendor, max_length=28)
    return sanitize_caption(ip or str(device.get("mac", "device"))[-8:], max_length=28)


class Plugin(BasePlugin):
    """Privacy-first Home LAN Radar plugin backed by a read-only host snapshot file."""

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "lan_radar_state.json"
        return self.plugin_dir.parent.parent / "data" / "lan_radar_state.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 2,
            "baseline_seeded": False,
            "last_ingested_scanned_at": "",
            "known_macs": [],
            "friends": {},  # mac -> {mac, name, device_label, added_at}
            "location_friends": {},  # friend_key -> {name, status, changed_at, last_seen, source}
            "devices": {},  # mac -> {mac, ip, hostname, vendor, is_self, first_seen, last_seen}
            "pending_newcomers": [],  # list of macs alerted as newcomers until classified
            "friend_presence": {},  # friend_key -> {name, status, last_seen, changed_at}
            "active_event": None,
            "last_snapshot_meta": {},
        }
        if not path.exists():
            return default_state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default_state)
                merged.update(raw)
                return merged
        except Exception as exc:
            logger.warning("Failed to read lan_radar state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    def _read_snapshot(
        self, snapshot_path_str: str, now_utc: datetime, stale_minutes: float
    ) -> tuple[str, dict[str, Any] | None, int | None]:
        """Validate and parse the read-only host snapshot file.

        Returns `(status, parsed_snapshot_or_None, age_seconds_or_None)` where status is
        one of `'active'`, `'stale'`, `'not_configured'`, or `'invalid'`.
        """
        path = Path(str(snapshot_path_str or "/app/radar/snapshot.json"))
        if not path.exists() or not path.is_file():
            return "not_configured", None, None

        try:
            size = path.stat().st_size
            if size <= 0 or size > MAX_SNAPSHOT_BYTES:
                logger.warning("lan_radar snapshot size out of bounds (%d bytes): %s", size, path)
                return "invalid", None, None
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("lan_radar snapshot unreadable (%s): %s", path, exc)
            return "invalid", None, None

        if not isinstance(raw, dict) or not isinstance(raw.get("devices"), list):
            return "invalid", None, None

        scanned_dt = _parse_iso(raw.get("scanned_at"))
        if scanned_dt is None:
            return "invalid", None, None

        age_seconds = max(0, int((now_utc - scanned_dt).total_seconds()))

        clean_devices: list[dict[str, Any]] = []
        seen_macs: set[str] = set()
        for item in raw["devices"][:512]:
            if not isinstance(item, dict):
                continue
            mac = normalize_mac(item.get("mac", ""))
            if not mac or mac in seen_macs:
                continue
            ip_str = str(item.get("ip", "")).strip()
            try:
                ip_str = str(ipaddress.IPv4Address(ip_str))
            except ValueError:
                continue
            hostname = sanitize_caption(str(item.get("hostname") or ""), max_length=64)
            if hostname == "Loading caffeine..." or hostname == "Still compiling...":
                hostname = ""
            vendor = str(item.get("vendor") or "").strip()
            if not vendor:
                vendor = lookup_vendor(mac)
            else:
                vendor = sanitize_caption(vendor, max_length=40)
            seen_macs.add(mac)
            clean_devices.append(
                {
                    "mac": mac,
                    "ip": ip_str,
                    "hostname": hostname,
                    "vendor": vendor,
                    "is_self": bool(item.get("is_self", False)),
                }
            )

        parsed = {
            "version": int(raw.get("version", 1)),
            "scanned_at": scanned_dt.isoformat(),
            "host_ip": str(raw.get("host_ip") or ""),
            "subnet": str(raw.get("subnet") or ""),
            "devices": clean_devices,
        }
        if age_seconds > int(max(1, stale_minutes) * 60):
            return "stale", parsed, age_seconds
        return "active", parsed, age_seconds

    def _ingest_snapshot(
        self,
        state: dict[str, Any],
        snapshot: dict[str, Any],
        now_utc: datetime,
        settings: dict[str, Any],
    ) -> bool:
        """Merge fresh snapshot into state, detect newcomers and (optionally) ARP friend transitions."""
        scan_iso = snapshot["scanned_at"]
        if state.get("baseline_seeded", False) and state.get("last_ingested_scanned_at") == scan_iso:
            return False

        now_iso = now_utc.isoformat()
        alert_newcomers = bool(settings.get("alert_newcomers", True))
        use_arp_friends = bool(settings.get("use_arp_for_friends", False))
        away_grace_min = max(1.0, float(settings.get("away_grace_minutes", 12)))
        event_display_min = max(1.0, float(settings.get("event_display_minutes", 3)))

        state["last_ingested_scanned_at"] = scan_iso
        state["last_snapshot_meta"] = {
            "scanned_at": scan_iso,
            "host_ip": snapshot.get("host_ip", ""),
            "subnet": snapshot.get("subnet", ""),
        }

        devices_map: dict[str, dict[str, Any]] = state.setdefault("devices", {})
        known_set: set[str] = set(state.get("known_macs") or [])
        friends_map: dict[str, dict[str, Any]] = state.setdefault("friends", {})
        location_friends: dict[str, dict[str, Any]] = state.setdefault("location_friends", {})
        pending_newcomers: set[str] = set(state.get("pending_newcomers") or [])

        current_macs: set[str] = set()
        newcomers_this_scan: list[dict[str, Any]] = []

        for dev in snapshot["devices"]:
            mac = dev["mac"]
            current_macs.add(mac)
            prev = devices_map.get(mac, {})
            merged = {
                "mac": mac,
                "ip": dev["ip"],
                "hostname": dev["hostname"] or prev.get("hostname", ""),
                "vendor": dev["vendor"] if dev["vendor"] != "Unknown" else (prev.get("vendor") or dev["vendor"]),
                "is_self": bool(dev.get("is_self", False) or prev.get("is_self", False)),
                "first_seen": prev.get("first_seen") or scan_iso,
                "last_seen": scan_iso,
            }
            devices_map[mac] = merged

            if not state.get("baseline_seeded", False):
                known_set.add(mac)
            elif (
                not merged["is_self"]
                and mac not in known_set
                and mac not in friends_map
                and mac not in pending_newcomers
            ):
                pending_newcomers.add(mac)
                newcomers_this_scan.append(merged)

        if not state.get("baseline_seeded", False):
            state["baseline_seeded"] = True
            state["known_macs"] = sorted(known_set)
            state["pending_newcomers"] = sorted(pending_newcomers)
            return True

        # Group MAC-tracked friends by case-insensitive name (only drives greet/bye when use_arp_for_friends=True
        # and person is not already managed by GPS location_friends)
        friend_groups: dict[str, list[dict[str, Any]]] = {}
        for mac, entry in friends_map.items():
            fname = str(entry.get("name") or "").strip()
            if not fname:
                continue
            key = fname.lower()
            friend_groups.setdefault(key, []).append(entry)

        presence: dict[str, dict[str, Any]] = state.setdefault("friend_presence", {})
        new_event: dict[str, Any] | None = None

        if use_arp_friends:
            for key, entries in sorted(friend_groups.items()):
                if key in location_friends:
                    continue  # GPS location presence takes priority over ARP for this person
                display_name = str(entries[0]["name"]).strip()
                macs = [e["mac"] for e in entries]
                any_online_now = any(m in current_macs for m in macs)

                latest_dt: datetime | None = None
                for m in macs:
                    d_info = devices_map.get(m)
                    dt = _parse_iso(d_info.get("last_seen")) if d_info else None
                    if dt is not None and (latest_dt is None or dt > latest_dt):
                        latest_dt = dt

                prev_entry = presence.get(key)
                if prev_entry is None:
                    status = "home" if any_online_now else "away"
                    presence[key] = {
                        "name": display_name,
                        "status": status,
                        "last_seen": latest_dt.isoformat() if latest_dt else None,
                        "changed_at": now_iso,
                    }
                    continue

                prev_status = prev_entry.get("status", "away")
                prev_entry["name"] = display_name
                if latest_dt is not None:
                    prev_entry["last_seen"] = latest_dt.isoformat()

                if any_online_now and prev_status == "away":
                    prev_entry["status"] = "home"
                    prev_entry["changed_at"] = now_iso
                    expires = (now_utc + timedelta(minutes=event_display_min)).isoformat()
                    new_event = {
                        "type": "friend_arrived",
                        "label": display_name,
                        "mac": next((m for m in macs if m in current_macs), macs[0]),
                        "source": "arp",
                        "created_at": now_iso,
                        "expires_at": expires,
                        "acknowledged": False,
                        "event_signature": f"radar:home:{_slug(display_name)}:{now_utc.strftime('%Y%m%d%H%M')}",
                    }
                elif not any_online_now and prev_status == "home":
                    mins_since_seen = (
                        (now_utc - latest_dt).total_seconds() / 60.0 if latest_dt else away_grace_min + 1.0
                    )
                    if mins_since_seen >= away_grace_min:
                        prev_entry["status"] = "away"
                        prev_entry["changed_at"] = now_iso
                        expires = (now_utc + timedelta(minutes=event_display_min)).isoformat()
                        new_event = {
                            "type": "friend_left",
                            "label": display_name,
                            "mac": macs[0],
                            "source": "arp",
                            "created_at": now_iso,
                            "expires_at": expires,
                            "acknowledged": False,
                            "event_signature": f"radar:bye:{_slug(display_name)}:{now_utc.strftime('%Y%m%d%H%M')}",
                        }

        # Newcomer alert (if no friend event fired on this exact scan)
        if newcomers_this_scan and alert_newcomers and new_event is None:
            first_new = newcomers_this_scan[0]
            label = _short_device_label(first_new)
            expires = (now_utc + timedelta(minutes=event_display_min)).isoformat()
            new_event = {
                "type": "newcomer",
                "label": label,
                "mac": first_new["mac"],
                "ip": first_new["ip"],
                "vendor": first_new["vendor"],
                "hostname": first_new["hostname"],
                "created_at": now_iso,
                "expires_at": expires,
                "acknowledged": False,
                "event_signature": f"radar:new:{first_new['mac'].replace(':', '')}:{now_utc.strftime('%Y%m%d%H%M%S')}",
            }

        if new_event is not None:
            state["active_event"] = new_event

        state["known_macs"] = sorted(known_set)
        state["pending_newcomers"] = sorted(pending_newcomers)
        return True

    def _build_event_context(
        self, event: dict[str, Any], now_utc: datetime
    ) -> PluginContext | None:
        if not event or event.get("acknowledged"):
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        ev_type = event.get("type", "")
        label = sanitize_caption(str(event.get("label") or "Someone"), max_length=24)
        sig = str(event.get("event_signature") or "")

        if ev_type == "friend_arrived":
            via = "location geofence" if event.get("source") == "location" else "home Wi-Fi"
            return PluginContext(
                badge="WELCOME",
                summary=f"Friend {label} just arrived home ({via})!",
                details=(
                    f"Home Radar detected {label} arriving home via {via}. "
                    f"Greet {label} warmly by name with cozy ByteSloth wit."
                ),
                preferred_emotion="welcome_home",
                info_line=sanitize_caption(f"HOME: {label}", max_length=22),
                event_signature=sig,
                live_poll_seconds=15,
                fallback_captions=[
                    f"Welcome home, {label}! Coffee pot is warming up.",
                    f"{label} is back home! Hide the snacks.",
                    f"Hey {label}, glad you made it back to base!",
                ],
            )

        if ev_type == "friend_left":
            via = "location geofence" if event.get("source") == "location" else "home Wi-Fi"
            return PluginContext(
                badge="BYE",
                summary=f"Friend {label} just left home ({via}).",
                details=(
                    f"Home Radar confirmed {label} left home via {via}. "
                    f"Say a friendly see-you-later to {label} by name."
                ),
                preferred_emotion="see_you_later",
                info_line=sanitize_caption(f"BYE: {label}", max_length=22),
                event_signature=sig,
                live_poll_seconds=15,
                fallback_captions=[
                    f"See you later, {label}! I will guard the desk.",
                    f"Safe travels, {label}! Keeping the coffee warm.",
                    f"Bye {label}! Do not forget snacks on the way back.",
                ],
            )

        if ev_type == "newcomer":
            ip = str(event.get("ip") or "")
            vendor = str(event.get("vendor") or "Unknown")
            mac_tail = str(event.get("mac") or "")[-8:]
            info = sanitize_caption(f"NEW: {label}", max_length=22)
            return PluginContext(
                badge="NEWCOMER",
                summary=f"New unknown device joined the home network: {label} ({vendor}, {ip}).",
                details=(
                    f"Home LAN Radar spotted an unfamiliar device on the home LAN: "
                    f"name/label={label}, vendor={vendor}, ip={ip}, mac_tail={mac_tail}. "
                    f"React like a playful detective asking who just joined the Wi-Fi."
                ),
                preferred_emotion="newcomer",
                info_line=info,
                event_signature=sig,
                live_poll_seconds=15,
                fallback_captions=[
                    f"New device spotted: {label}. Friend or Wi-Fi ninja?",
                    f"Who just joined my LAN? ({label})",
                    f"Radar ping! Unfamiliar guest: {label}.",
                ],
            )

        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        snapshot_path = str(settings.get("snapshot_path") or "/app/radar/snapshot.json")
        stale_min = float(settings.get("stale_snapshot_minutes", 10))

        state = self._load_state(settings)
        status, snapshot, _ = self._read_snapshot(snapshot_path, now_utc, stale_min)
        if status == "active" and snapshot is not None:
            if self._ingest_snapshot(state, snapshot, now_utc, settings):
                self._save_state(state, settings)

        # Always check active_event even if LAN snapshot is not configured so GPS webhooks work standalone!
        return self._build_event_context(state.get("active_event") or {}, now_utc)

    # ---- Admin Dashboard Helper API (called by ByteSlothService) ----

    def get_dashboard_state(
        self, now: datetime, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """Return structured LAN devices + tracked friends payload for the two-panel Web UI."""
        now_utc = _to_utc(now)
        snapshot_path = str(settings.get("snapshot_path") or "/app/radar/snapshot.json")
        stale_min = float(settings.get("stale_snapshot_minutes", 10))

        status, snapshot, age_seconds = self._read_snapshot(snapshot_path, now_utc, stale_min)
        state = self._load_state(settings)

        if status == "active" and snapshot is not None:
            if self._ingest_snapshot(state, snapshot, now_utc, settings):
                self._save_state(state, settings)

        known_set = set(state.get("known_macs") or [])
        friends_map: dict[str, dict[str, Any]] = state.get("friends") or {}
        location_friends: dict[str, dict[str, Any]] = state.get("location_friends") or {}
        pending_newcomers = set(state.get("pending_newcomers") or [])
        devices_map: dict[str, dict[str, Any]] = state.get("devices") or {}
        presence_map: dict[str, dict[str, Any]] = state.get("friend_presence") or {}

        devices_list: list[dict[str, Any]] = []
        for mac, dev in devices_map.items():
            last_dt = _parse_iso(dev.get("last_seen"))
            secs_ago = max(0, int((now_utc - last_dt).total_seconds())) if last_dt else None
            is_online = (
                status == "active"
                and secs_ago is not None
                and secs_ago <= ONLINE_DISPLAY_WINDOW_SECONDS
            )
            friend_entry = friends_map.get(mac)
            is_friend = friend_entry is not None
            is_known = mac in known_set
            is_newcomer = (mac in pending_newcomers) and not is_friend and not is_known and not dev.get("is_self")
            devices_list.append(
                {
                    "mac": mac,
                    "ip": dev.get("ip", ""),
                    "hostname": dev.get("hostname", ""),
                    "vendor": dev.get("vendor", "Unknown"),
                    "display_label": _short_device_label(dev),
                    "is_self": bool(dev.get("is_self", False)),
                    "online": is_online,
                    "is_friend": is_friend,
                    "friend_name": friend_entry.get("name", "") if friend_entry else "",
                    "is_known": is_known,
                    "is_newcomer": is_newcomer,
                    "first_seen": dev.get("first_seen"),
                    "last_seen": dev.get("last_seen"),
                    "seconds_ago": secs_ago,
                }
            )

        devices_list.sort(
            key=lambda d: (
                0 if d["is_newcomer"] else 1,
                0 if d["online"] else 1,
                1 if d["is_self"] else 0,
                -(_parse_iso(d.get("last_seen")).timestamp() if _parse_iso(d.get("last_seen")) else 0.0),
            )
        )

        # Build grouped Friends list (merging GPS location_friends + MAC-followed friends)
        grouped: dict[str, dict[str, Any]] = {}
        for key, loc in location_friends.items():
            fname = str(loc.get("name") or "").strip()
            if not fname:
                continue
            grouped[key] = {
                "name": fname,
                "status": loc.get("status", "away"),
                "source": "location",
                "changed_at": loc.get("changed_at"),
                "last_seen": loc.get("last_seen"),
                "devices": [],
            }

        for mac, entry in friends_map.items():
            fname = str(entry.get("name") or "").strip()
            if not fname:
                continue
            key = fname.lower()
            dev = devices_map.get(mac, {})
            last_dt = _parse_iso(dev.get("last_seen"))
            secs_ago = max(0, int((now_utc - last_dt).total_seconds())) if last_dt else None
            is_online = (
                status == "active"
                and secs_ago is not None
                and secs_ago <= ONLINE_DISPLAY_WINDOW_SECONDS
            )
            pres = presence_map.get(key, {})
            grp = grouped.setdefault(
                key,
                {
                    "name": fname,
                    "status": pres.get("status") or ("home" if is_online else "away"),
                    "source": "arp",
                    "changed_at": pres.get("changed_at"),
                    "last_seen": pres.get("last_seen"),
                    "devices": [],
                },
            )
            grp["devices"].append(
                {
                    "mac": mac,
                    "ip": dev.get("ip", ""),
                    "hostname": dev.get("hostname", ""),
                    "vendor": dev.get("vendor", "Unknown"),
                    "device_label": entry.get("device_label") or _short_device_label(dev),
                    "online": is_online,
                    "last_seen": dev.get("last_seen"),
                    "seconds_ago": secs_ago,
                }
            )

        friends_list = sorted(
            grouped.values(),
            key=lambda f: (0 if f["status"] == "home" else 1, f["name"].lower()),
        )

        active_event = state.get("active_event")
        active_event_live = None
        if active_event and not active_event.get("acknowledged"):
            exp = _parse_iso(active_event.get("expires_at"))
            if exp and now_utc < exp:
                active_event_live = active_event

        meta = state.get("last_snapshot_meta") or {}
        if snapshot:
            meta = {
                "scanned_at": snapshot["scanned_at"],
                "host_ip": snapshot.get("host_ip", ""),
                "subnet": snapshot.get("subnet", ""),
            }

        return {
            "installed": True,
            "scanner_status": status,
            "snapshot_path": snapshot_path,
            "scanned_at": meta.get("scanned_at"),
            "snapshot_age_seconds": age_seconds,
            "subnet": meta.get("subnet", ""),
            "host_ip": meta.get("host_ip", ""),
            "baseline_seeded": bool(state.get("baseline_seeded", False)),
            "active_event": active_event_live,
            "devices": devices_list,
            "friends": friends_list,
            "counts": {
                "online": sum(1 for d in devices_list if d["online"]),
                "total": len(devices_list),
                "newcomers": sum(1 for d in devices_list if d["is_newcomer"]),
                "friends_home": sum(1 for f in friends_list if f["status"] == "home"),
                "friends_total": len(friends_list),
            },
        }

    def follow_as_friend(
        self,
        mac: str,
        friend_name: str,
        device_label: str = "",
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm = normalize_mac(mac)
        if not norm:
            raise ValueError(f"Invalid MAC address: {mac!r}")
        clean_name = sanitize_caption(friend_name, max_length=40)
        if not clean_name or clean_name in {"Loading caffeine...", "Still compiling..."}:
            raise ValueError("Please provide a valid ASCII friend name.")

        now_utc = _to_utc(now)
        state = self._load_state(settings)
        friends_map: dict[str, dict[str, Any]] = state.setdefault("friends", {})
        known_set = set(state.get("known_macs") or [])
        pending = set(state.get("pending_newcomers") or [])
        devices_map: dict[str, dict[str, Any]] = state.setdefault("devices", {})
        presence_map: dict[str, dict[str, Any]] = state.setdefault("friend_presence", {})

        dev = devices_map.get(norm, {})
        old_entry = friends_map.get(norm)
        old_key = str(old_entry.get("name", "")).strip().lower() if old_entry else ""

        label = sanitize_caption(device_label, max_length=40) if device_label.strip() else _short_device_label(dev)
        friends_map[norm] = {
            "mac": norm,
            "name": clean_name,
            "device_label": label,
            "added_at": old_entry.get("added_at") if old_entry else now_utc.isoformat(),
        }
        known_set.add(norm)
        pending.discard(norm)

        # Clean up old friend group if renamed and no other MACs remain under old_key
        new_key = clean_name.lower()
        if old_key and old_key != new_key:
            still_used = any(
                str(e.get("name", "")).strip().lower() == old_key for e in friends_map.values()
            )
            if not still_used:
                presence_map.pop(old_key, None)

        # Initialize presence based on current online state so already-home friends don't false-trigger
        last_dt = _parse_iso(dev.get("last_seen"))
        is_online = last_dt is not None and (now_utc - last_dt).total_seconds() <= ONLINE_DISPLAY_WINDOW_SECONDS
        if new_key not in presence_map:
            presence_map[new_key] = {
                "name": clean_name,
                "status": "home" if is_online else "away",
                "last_seen": dev.get("last_seen"),
                "changed_at": now_utc.isoformat(),
            }
        else:
            presence_map[new_key]["name"] = clean_name
            if is_online:
                presence_map[new_key]["status"] = "home"

        # Acknowledge any pending newcomer banner for this MAC
        ev = state.get("active_event")
        if ev and ev.get("type") == "newcomer" and ev.get("mac") == norm:
            ev["acknowledged"] = True

        state["known_macs"] = sorted(known_set)
        state["pending_newcomers"] = sorted(pending)
        self._save_state(state, settings)
        return self.get_dashboard_state(now_utc, settings or {})

    def unfollow_friend(
        self,
        mac: str,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm = normalize_mac(mac)
        if not norm:
            raise ValueError(f"Invalid MAC address: {mac!r}")
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        friends_map: dict[str, dict[str, Any]] = state.setdefault("friends", {})
        known_set = set(state.get("known_macs") or [])
        presence_map: dict[str, dict[str, Any]] = state.setdefault("friend_presence", {})

        removed = friends_map.pop(norm, None)
        known_set.add(norm)  # Keep in known list so unfollowing never causes a newcomer alert
        if removed:
            old_key = str(removed.get("name", "")).strip().lower()
            still_used = any(
                str(e.get("name", "")).strip().lower() == old_key for e in friends_map.values()
            )
            if not still_used:
                presence_map.pop(old_key, None)

        state["known_macs"] = sorted(known_set)
        self._save_state(state, settings)
        return self.get_dashboard_state(now_utc, settings or {})

    def mark_known(
        self,
        mac: str,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm = normalize_mac(mac)
        if not norm:
            raise ValueError(f"Invalid MAC address: {mac!r}")
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        known_set = set(state.get("known_macs") or [])
        pending = set(state.get("pending_newcomers") or [])

        known_set.add(norm)
        pending.discard(norm)

        ev = state.get("active_event")
        if ev and ev.get("type") == "newcomer" and ev.get("mac") == norm:
            ev["acknowledged"] = True

        state["known_macs"] = sorted(known_set)
        state["pending_newcomers"] = sorted(pending)
        self._save_state(state, settings)
        return self.get_dashboard_state(now_utc, settings or {})

    def dismiss_active_event(
        self,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        ev = state.get("active_event")
        if isinstance(ev, dict):
            ev["acknowledged"] = True
        self._save_state(state, settings)
        return self.get_dashboard_state(now_utc, settings or {})

    def set_location_presence(
        self,
        person: str,
        state_val: str,
        *,
        token: str = "",
        require_token: bool = True,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Update a person's GPS/location Home/Away status (called by iOS Shortcuts / Apple Home / HA)."""
        cfg = settings or {}
        expected_token = str(cfg.get("webhook_token") or "").strip()
        if require_token and expected_token:
            if not hmac.compare_digest(str(token or "").strip(), expected_token):
                raise ValueError("Invalid webhook token.")

        clean_name = sanitize_caption(person, max_length=40)
        if not clean_name or clean_name in {"Loading caffeine...", "Still compiling..."}:
            raise ValueError("Please provide a valid ASCII person name.")

        norm_state = str(state_val or "").strip().lower()
        if norm_state in {"home", "arrive", "arrived", "in", "enter", "entered"}:
            target = "home"
        elif norm_state in {"away", "leave", "left", "out", "exit", "exited"}:
            target = "away"
        else:
            raise ValueError(f"Invalid presence state {state_val!r}; expected 'home' or 'away'.")

        now_utc = _to_utc(now)
        now_iso = now_utc.isoformat()
        event_display_min = max(1.0, float(cfg.get("event_display_minutes", 3)))

        state = self._load_state(cfg)
        loc_map: dict[str, dict[str, Any]] = state.setdefault("location_friends", {})
        key = clean_name.lower()
        prev = loc_map.get(key)
        prev_status = prev.get("status") if prev else None

        loc_map[key] = {
            "name": clean_name,
            "status": target,
            "changed_at": now_iso if prev_status != target else (prev.get("changed_at") or now_iso),
            "last_seen": now_iso,
            "source": "location",
        }

        if prev_status != target:
            expires = (now_utc + timedelta(minutes=event_display_min)).isoformat()
            ev_type = "friend_arrived" if target == "home" else "friend_left"
            state["active_event"] = {
                "type": ev_type,
                "label": clean_name,
                "source": "location",
                "created_at": now_iso,
                "expires_at": expires,
                "acknowledged": False,
                "event_signature": f"radar:loc:{target}:{_slug(clean_name)}:{now_utc.strftime('%Y%m%d%H%M%S')}",
            }
            msg = (
                f"Welcome home triggered for {clean_name}!"
                if target == "home"
                else f"See you later triggered for {clean_name}!"
            )
        else:
            msg = f"{clean_name} is already marked {target}."

        self._save_state(state, cfg)
        return msg, self.get_dashboard_state(now_utc, cfg)

    def remove_location_friend(
        self,
        person: str,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        loc_map: dict[str, dict[str, Any]] = state.setdefault("location_friends", {})
        loc_map.pop(str(person or "").strip().lower(), None)
        self._save_state(state, settings)
        return self.get_dashboard_state(now_utc, settings or {})

    # ---- Generic ByteSloth Declarative UI & Action Bridge ----

    @staticmethod
    def _format_ago(seconds: int | None) -> str:
        if seconds is None:
            return "never"
        if seconds < 60:
            return f"{seconds}s ago"
        mins = seconds // 60
        if mins < 60:
            return f"{mins}m ago"
        return f"{mins // 60}h {mins % 60}m ago"

    @staticmethod
    def _suggest_friend_name(hostname: str) -> str:
        raw = str(hostname or "").strip()
        if not raw:
            return ""
        cleaned = re.sub(
            r"[-_ ]?(iphone|ipad|android|phone|pixel|galaxy|macbook|laptop|watch|air).*$",
            "",
            raw,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"['’]s$", "", cleaned, flags=re.IGNORECASE)
        if "iphone" in raw.lower() and len(cleaned) > 4 and cleaned.endswith("s"):
            cleaned = cleaned[:-1]
        cleaned = re.sub(r"[-_]+", " ", cleaned).strip()
        return (cleaned or raw)[:32]

    def get_ui_state(self, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
        """Return generic declarative `two_column_tracker` JSON view for ByteSloth core."""
        raw = self.get_dashboard_state(now, settings)
        counts = raw["counts"]
        status = raw["scanner_status"]

        if status == "active":
            status_text = f"Active ({self._format_ago(raw['snapshot_age_seconds'])})"
            status_tone = "ok"
        elif status == "stale":
            status_text = f"Stale ({self._format_ago(raw['snapshot_age_seconds'])}) - Dormant"
            status_tone = "warn"
        elif status == "invalid":
            status_text = "Invalid Snapshot - Dormant"
            status_tone = "warn"
        else:
            status_text = "Host Probe Not Set Up - Dormant"
            status_tone = "muted"

        badge = f"!{counts['newcomers']}" if counts["newcomers"] > 0 else str(counts["friends_home"])

        banner = None
        ev = raw.get("active_event")
        if ev:
            ev_type = ev.get("type", "")
            label = ev.get("label", "")
            if ev_type == "friend_arrived":
                text = f"Active E-Ink Banner: Welcome Home, {label}!"
                tone = "ok"
            elif ev_type == "friend_left":
                text = f"Active E-Ink Banner: See You Later, {label}"
                tone = "ok"
            else:
                ip = f" / {ev['ip']}" if ev.get("ip") else ""
                text = f"Active E-Ink Alert: Newcomer detected ({label}{ip})"
                tone = "warn"
            banner = {
                "text": text,
                "tone": tone,
                "action": {"name": "dismiss", "label": "Dismiss Banner", "payload": {}},
            }

        left_items: list[dict[str, Any]] = []
        for d in raw["devices"]:
            tags: list[dict[str, str]] = []
            if d["is_newcomer"]:
                tags.append({"text": "NEWCOMER", "tone": "warn"})
            if d["is_self"]:
                tags.append({"text": "THIS PI", "tone": "muted"})
            if d["is_friend"]:
                tags.append({"text": f"FRIEND: {d['friend_name']}", "tone": "ok"})
            elif d["is_known"] and not d["is_self"]:
                tags.append({"text": "KNOWN", "tone": "muted"})

            item_dict: dict[str, Any] = {
                "id": d["mac"],
                "title": d["display_label"] or d["ip"] or d["mac"],
                "online": bool(d["online"]),
                "highlight": "warn" if d["is_newcomer"] else ("" if d["online"] else "muted"),
                "time_label": self._format_ago(d["seconds_ago"]),
                "meta": f"{d['ip'] or '--'} · {d['mac']} · {d['vendor'] or 'Unknown'}",
                "tags": tags,
            }
            if not d["is_self"] and not d["is_friend"]:
                item_dict["input"] = {
                    "key": "friend_name",
                    "placeholder": "Friend name (e.g. Sergei)",
                    "value": self._suggest_friend_name(d.get("hostname", "")),
                    "max_length": 40,
                }
                actions = [
                    {
                        "name": "follow",
                        "label": "Follow as Friend ->",
                        "style": "primary",
                        "include_input": True,
                        "payload": {"mac": d["mac"], "device_label": d["display_label"] or ""},
                    }
                ]
                if d["is_newcomer"]:
                    actions.append(
                        {
                            "name": "mark_known",
                            "label": "Mark Known",
                            "style": "secondary",
                            "payload": {"mac": d["mac"]},
                        }
                    )
                item_dict["actions"] = actions
            left_items.append(item_dict)

        right_items: list[dict[str, Any]] = []
        for f in raw["friends"]:
            is_home = f["status"] == "home"
            sub_items = []
            for dev in f["devices"]:
                ip_part = f" · {dev['ip']}" if dev.get("ip") else ""
                sub_items.append(
                    {
                        "title": dev["device_label"] or dev["hostname"] or dev["ip"] or dev["mac"],
                        "meta": f"({dev['mac']}{ip_part})",
                        "online": bool(dev["online"]),
                        "actions": [
                            {
                                "name": "follow",
                                "label": "Rename",
                                "style": "ghost",
                                "prompt": {
                                    "key": "friend_name",
                                    "message": "New friend name (use the same name on multiple devices to group them):",
                                    "default": f["name"],
                                },
                                "payload": {
                                    "mac": dev["mac"],
                                    "device_label": dev["device_label"] or "",
                                },
                            },
                            {
                                "name": "unfollow",
                                "label": "<- Unfollow",
                                "style": "ghost",
                                "payload": {"mac": dev["mac"]},
                            },
                        ],
                    }
                )
            is_gps = f.get("source") == "location"
            source_tag = (
                {"text": "GPS", "tone": "ok"} if is_gps else {"text": "MAC", "tone": "muted"}
            )
            quick_actions = [
                {
                    "name": "set_person_state",
                    "label": "Set Away" if is_home else "Set Home",
                    "style": "secondary",
                    "payload": {"person": f["name"], "state": "away" if is_home else "home"},
                }
            ]
            if is_gps and not f["devices"]:
                quick_actions.append(
                    {
                        "name": "remove_person",
                        "label": "Remove",
                        "style": "ghost",
                        "payload": {"person": f["name"]},
                    }
                )
            right_items.append(
                {
                    "id": f["name"].lower(),
                    "title": f["name"],
                    "online": is_home,
                    "highlight": "" if is_home else "muted",
                    "time_label": (
                        "GPS webhook"
                        if (is_gps and not f["devices"])
                        else f"{len(f['devices'])} device(s)"
                    ),
                    "tags": [
                        {"text": "HOME" if is_home else "AWAY", "tone": "ok" if is_home else "muted"},
                        source_tag,
                    ],
                    "actions": quick_actions,
                    "sub_items": sub_items,
                }
            )

        mode_label = (
            "Hybrid (GPS + ARP Friends)"
            if settings.get("use_arp_for_friends", False)
            else "Hybrid (LAN Newcomers + GPS Greet/Bye)"
        )
        return {
            "badge": badge,
            "status_text": status_text,
            "status_tone": status_tone,
            "show_setup_guide": status != "active" and not raw["friends"],
            "meta": [
                {"label": "Mode", "value": mode_label},
                {"label": "Snapshot", "value": raw["snapshot_path"], "code": True},
                {"label": "Subnet", "value": raw["subnet"] or "--"},
                {"label": "Online", "value": f"{counts['online']} / {counts['total']}"},
                {"label": "Newcomers", "value": str(counts["newcomers"])},
                {"label": "Friends Home", "value": f"{counts['friends_home']} / {counts['friends_total']}"},
            ],
            "banner": banner,
            "left_count": f"{counts['online']} online / {counts['total']} seen",
            "left_empty": (
                "No LAN devices reported in the latest snapshot yet."
                if status == "active"
                else "Host LAN probe is not configured yet. Follow the Quick Setup Guide above to enable discovery."
            ),
            "left_items": left_items,
            "right_count": f"{counts['friends_home']} / {counts['friends_total']} home",
            "right_empty": "No friends tracked yet. Send a Location webhook from iOS Shortcuts / Apple Home, or follow a device on the left.",
            "right_items": right_items,
        }

    def handle_action(
        self,
        action: str,
        payload: dict[str, Any],
        now: datetime,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatch declarative UI & Location webhook actions."""
        if action == "presence":
            person = str(payload.get("person") or payload.get("name") or "").strip()
            state_val = str(payload.get("state") or payload.get("status") or "").strip()
            token = str(payload.get("token") or "")
            msg, _ = self.set_location_presence(
                person, state_val, token=token, require_token=True, now=now, settings=settings
            )
        elif action == "set_person_state":
            person = str(payload.get("person") or "").strip()
            state_val = str(payload.get("state") or "").strip()
            msg, _ = self.set_location_presence(
                person, state_val, require_token=False, now=now, settings=settings
            )
        elif action == "remove_person":
            person = str(payload.get("person") or "").strip()
            self.remove_location_friend(person, now=now, settings=settings)
            msg = f"Removed {person} from GPS presence"
        elif action == "follow":
            mac = str(payload.get("mac") or "")
            friend_name = str(payload.get("friend_name") or "").strip()
            device_label = str(payload.get("device_label") or "")
            self.follow_as_friend(mac, friend_name, device_label, now=now, settings=settings)
            msg = f"Now following {friend_name}!"
        elif action == "unfollow":
            mac = str(payload.get("mac") or "")
            self.unfollow_friend(mac, now=now, settings=settings)
            msg = "Unfollowed device (moved back to Known)"
        elif action == "mark_known":
            mac = str(payload.get("mac") or "")
            self.mark_known(mac, now=now, settings=settings)
            msg = "Device marked as known"
        elif action == "dismiss":
            self.dismiss_active_event(now=now, settings=settings)
            msg = "Radar banner dismissed"
        else:
            raise ValueError(f"Unknown lan_radar action: {action!r}")

        return {
            "message": msg,
            "view": self.get_ui_state(now, settings),
        }

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="radar_welcome_home",
                label="Radar: Friend Home",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="WELCOME",
                    summary="Friend Sergei just arrived home on the Wi-Fi!",
                    details="Home LAN Radar detected Sergei's iPhone reconnecting to the home network.",
                    preferred_emotion="welcome_home",
                    info_line="HOME: Sergei",
                    fallback_captions=["Welcome home, Sergei! Coffee pot is warming up."],
                ),
            ),
            Scenario(
                id="radar_see_you_later",
                label="Radar: Friend Left",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="BYE",
                    summary="Friend Sergei just left home.",
                    details="Home LAN Radar confirmed Sergei's devices left the home Wi-Fi.",
                    preferred_emotion="see_you_later",
                    info_line="BYE: Sergei",
                    fallback_captions=["See you later, Sergei! I will guard the router."],
                ),
            ),
            Scenario(
                id="radar_newcomer",
                label="Radar: Newcomer!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="NEWCOMER",
                    summary="New unknown device joined the home network: GuestPhone (Apple, 192.168.0.45).",
                    details="Home LAN Radar spotted an unfamiliar device on the home LAN.",
                    preferred_emotion="newcomer",
                    info_line="NEW: Apple .45",
                    fallback_captions=["New device spotted: Apple .45. Friend or Wi-Fi ninja?"],
                ),
            ),
        ]
