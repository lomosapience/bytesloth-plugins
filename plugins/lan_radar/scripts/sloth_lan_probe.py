#!/usr/bin/env python3
"""Unprivileged, zero-capability host LAN ARP snapshot probe for ByteSloth `lan_radar`.

Security design:
- Pure Python 3 standard library only (no root, no sudo, no arp-scan, no nmap, no NET_RAW).
- Sends harmless 1-byte unprivileged UDP pokes across the local /24 subnet so the
  Linux kernel itself refreshes `/proc/net/arp` on the LAN interface.
- Reads `/proc/net/arp` (read-only) + performs bounded reverse-DNS lookups.
- Atomically writes a small JSON snapshot (chmod 0644) to a single dedicated drop file
  (default: `/var/lib/bytesloth-radar/snapshot.json`), which Docker mounts read-only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import ipaddress
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
ZERO_MAC = "00:00:00:00:00:00"
BROADCAST_MAC = "ff:ff:ff:ff:ff:ff"


def normalize_mac(raw: str) -> str | None:
    cleaned = raw.strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) == 6:
        cleaned = ":".join(p.zfill(2) for p in parts)
    if not MAC_RE.match(cleaned) or cleaned in {ZERO_MAC, BROADCAST_MAC}:
        return None
    return cleaned


def detect_local_ip() -> str:
    """Detect primary outbound LAN IPv4 without sending any external packets."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]
    except OSError:
        try:
            sock.connect(("1.1.1.1", 80))
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"
    finally:
        sock.close()


def poke_subnet_udp(network: ipaddress.IPv4Network, self_ip: str, settle_seconds: float = 0.85) -> None:
    """Send 1-byte unprivileged UDP packets across the /24 so the kernel resolves L2 ARP."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        for host in network.hosts():
            ip = str(host)
            if ip == self_ip:
                continue
            for port in (5353, 9):
                try:
                    sock.sendto(b"\x00", (ip, port))
                except OSError:
                    pass
    finally:
        sock.close()
    time.sleep(max(0.2, settle_seconds))


def read_linux_ip_neigh(network: ipaddress.IPv4Network) -> list[tuple[str, str]] | None:
    """Read actively REACHABLE neighbor entries via unprivileged `ip -4 neigh show`.

    Unlike `/proc/net/arp` (which leaves `STALE` departed devices flagged 0x2 for 15-30m),
    `ip neigh` exposes exact kernel states so departed phones drop offline cleanly.
    Returns None if `ip` binary is unavailable so caller can fall back to `/proc/net/arp`.
    """
    try:
        out = subprocess.check_output(["ip", "-4", "neigh", "show"], text=True, timeout=5)
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None

    entries: list[tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        ip_str = parts[0]
        state = parts[-1].upper()
        if state not in {"REACHABLE", "PERMANENT"}:
            continue
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if ip_obj not in network:
            continue
        if "lladdr" not in parts:
            continue
        ll_idx = parts.index("lladdr")
        if ll_idx + 1 >= len(parts):
            continue
        mac = normalize_mac(parts[ll_idx + 1])
        if mac:
            entries.append((str(ip_obj), mac))
    return entries


def read_linux_proc_arp(network: ipaddress.IPv4Network) -> list[tuple[str, str]]:
    """Read complete/reachable neighbor entries from `/proc/net/arp` inside `network`."""
    arp_path = Path("/proc/net/arp")
    if not arp_path.exists():
        return []
    entries: list[tuple[str, str]] = []
    for line in arp_path.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        ip_str, _hw_type, flags_str, mac_raw = parts[0], parts[1], parts[2], parts[3]
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
            flags = int(flags_str, 16)
        except ValueError:
            continue
        if ip_obj not in network:
            continue
        # ATF_COM (0x2) indicates a complete/valid ARP entry
        if (flags & 0x2) == 0:
            continue
        mac = normalize_mac(mac_raw)
        if mac:
            entries.append((str(ip_obj), mac))
    return entries


def read_macos_arp(network: ipaddress.IPv4Network) -> list[tuple[str, str]]:
    """Fallback for local macOS testing (`arp -an`)."""
    try:
        out = subprocess.check_output(["arp", "-an"], text=True, timeout=5)
    except Exception:
        return []
    entries: list[tuple[str, str]] = []
    line_re = re.compile(r"\((\d+\.\d+\.\d+\.\d+)\)\s+at\s+([0-9a-fA-F:]+)")
    for line in out.splitlines():
        m = line_re.search(line)
        if not m:
            continue
        ip_str, mac_raw = m.group(1), m.group(2)
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if ip_obj not in network:
            continue
        mac = normalize_mac(mac_raw)
        if mac:
            entries.append((str(ip_obj), mac))
    return entries


def resolve_hostname(ip: str) -> str:
    """Best-effort reverse DNS hostname cleanup."""
    try:
        host, _, _ = socket.gethostbyaddr(ip)
    except (socket.herror, socket.gaierror, OSError):
        return ""
    cleaned = host.strip()
    for suffix in (".local", ".lan", ".home", ".home.arpa"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    if cleaned == ip:
        return ""
    return cleaned[:64]


def resolve_hostnames_parallel(ips: list[str], timeout_sec: float = 4.0) -> dict[str, str]:
    results: dict[str, str] = {}
    if not ips:
        return results
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        fut_to_ip = {pool.submit(resolve_hostname, ip): ip for ip in ips}
        done, _ = concurrent.futures.wait(fut_to_ip.keys(), timeout=timeout_sec)
        for fut in done:
            ip = fut_to_ip[fut]
            try:
                results[ip] = fut.result()
            except Exception:
                results[ip] = ""
    return results


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_snapshot(subnet_arg: str | None = None, settle_seconds: float = 6.5) -> dict:
    host_ip = detect_local_ip()
    if subnet_arg:
        network = ipaddress.IPv4Network(subnet_arg, strict=False)
    else:
        network = ipaddress.IPv4Network(f"{host_ip}/24", strict=False)

    if network.prefixlen < 22:
        raise ValueError(f"Refusing to probe oversized subnet {network} (must be /22 or smaller).")

    poke_subnet_udp(network, host_ip, settle_seconds=settle_seconds)

    if platform.system() == "Linux":
        neigh_pairs = read_linux_ip_neigh(network)
        pairs = neigh_pairs if neigh_pairs is not None else read_linux_proc_arp(network)
    else:
        pairs = read_macos_arp(network)

    # Deduplicate by MAC (keep latest IP if duplicated)
    by_mac: dict[str, str] = {}
    for ip, mac in pairs:
        by_mac[mac] = ip

    hostnames = resolve_hostnames_parallel(list(by_mac.values()))
    devices = [
        {
            "ip": ip,
            "mac": mac,
            "hostname": hostnames.get(ip, ""),
            "is_self": (ip == host_ip),
        }
        for mac, ip in sorted(by_mac.items(), key=lambda kv: ipaddress.IPv4Address(kv[1]))
    ]

    return {
        "version": 1,
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "host_ip": host_ip,
        "subnet": str(network),
        "devices": devices,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unprivileged ByteSloth LAN ARP snapshot probe."
    )
    parser.add_argument(
        "--output",
        default="/var/lib/bytesloth-radar/snapshot.json",
        help="Destination JSON file path (written atomically, mode 0644).",
    )
    parser.add_argument(
        "--subnet",
        default=None,
        help="Optional IPv4 CIDR override (default: local host /24).",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=6.5,
        help="Seconds to wait for kernel ARP DELAY->PROBE->REACHABLE resolution (default: 6.5).",
    )
    args = parser.parse_args(argv)

    snapshot = build_snapshot(subnet_arg=args.subnet, settle_seconds=args.settle)
    atomic_write_json(Path(args.output), snapshot)
    return 0


if __name__ == "__main__":
    sys.exit(main())
