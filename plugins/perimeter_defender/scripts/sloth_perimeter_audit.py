#!/usr/bin/env python3
"""ByteSloth Unprivileged Home Perimeter Security Audit Probe.

Runs once daily (03:30 via hardened systemd timer) as the dedicated `sloth-guard`
system user with zero Linux capabilities (`CapabilityBoundingSet=`).

Security controls:
- Reads `/var/lib/bytesloth-guard/control/policy.json` (read-only bind from
  ByteSloth's `data/guard_control/policy.json`) BEFORE launching `nmap`:
  - Kill switch (`scan_enabled`): safe-by-default (`false`). If missing or false,
    exits 0 immediately without sending a single packet.
  - Opt-in scan allowlist (`targets`): ONLY explicitly selected RFC1918 IPv4
    devices are scanned (empty list -> exits 0 with zero packets sent). Supports
    MAC->IP resolution via `ip -4 neigh show` and optional `lan_radar` snapshot,
    with `shell=False` (zero shell injection).
- Refuses public, loopback, link-local, and multicast IPs.
- Uses unprivileged `nmap -sT -sV --version-light` + passive local NSE scripts
  only (zero root, zero CAP_NET_RAW, zero brute-force/exploitation).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_OUTPUT = "/var/lib/bytesloth-guard/report.json"
DEFAULT_POLICY = "/var/lib/bytesloth-guard/control/policy.json"
DEFAULT_RADAR_SNAPSHOT = "/var/lib/bytesloth-guard/radar/snapshot.json"
DEFAULT_TOP_PORTS = 100
DEFAULT_NSE_SCRIPTS = (
    "ssl-cert,upnp-info,http-title,smb-security-mode,ssh2-enum-algos,ftp-anon"
)
MAX_POLICY_BYTES = 256 * 1024
MAX_TARGET_IPS = 128

MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
NEIGH_LINE_RE = re.compile(
    r"^(\d+\.\d+\.\d+\.\d+)\s+dev\s+\S+\s+lladdr\s+([0-9a-fA-F:]{17})\b"
)

WEAK_SSH_TOKENS = (
    "ssh-dss",
    "diffie-hellman-group1-sha1",
    "diffie-hellman-group-exchange-sha1",
    "arcfour",
    "3des-cbc",
    "aes128-cbc",
    "hmac-md5",
    "hmac-sha1-96",
)

HTTP_ADMIN_KEYWORDS = (
    "login",
    "admin",
    "router",
    "gateway",
    "config",
    "management",
    "dashboard",
    "camera",
    "ipcam",
    "nas",
    "synology",
    "proxmox",
    "pihole",
    "pi-hole",
    "openwrt",
    "fritz",
    "tplink",
    "tp-link",
    "netgear",
    "asus",
    "ubiquiti",
    "unifi",
    "portainer",
)

SEVERITY_RANK = {"HIGH": 0, "MEDIUM": 1, "INFO": 2}
SEVERITY_PENALTY = {"HIGH": 25, "MEDIUM": 10, "INFO": 0}


def _normalize_mac(raw: Any) -> str | None:
    cleaned = str(raw or "").strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) == 6:
        cleaned = ":".join(p.zfill(2) for p in parts)
    if not MAC_RE.match(cleaned) or cleaned in {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}:
        return None
    return cleaned


def _validate_private_ip(raw: Any) -> str | None:
    try:
        ip = ipaddress.IPv4Address(str(raw or "").strip())
    except ValueError:
        return None
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return None
    return str(ip)


def validate_private_subnet(cidr: str) -> ipaddress.IPv4Network:
    """Validate that target CIDR is strictly an RFC1918 private IPv4 subnet (/22../32)."""
    try:
        net = ipaddress.IPv4Network(str(cidr).strip(), strict=False)
    except ValueError as exc:
        raise ValueError(f"Invalid IPv4 subnet {cidr!r}: {exc}") from exc

    if not net.is_private or net.is_loopback or net.is_link_local or net.is_multicast:
        raise ValueError(
            f"Refusing to scan non-private subnet {net} (RFC1918 local LAN only)."
        )
    if net.prefixlen < 22:
        raise ValueError(
            f"Refusing to scan oversized subnet {net} (minimum prefix length is /22)."
        )
    return net


def load_policy(policy_path: Path) -> dict[str, Any]:
    """Read and validate the Admin Dashboard kill-switch & opt-in target allowlist JSON.

    Safe-by-default: if the policy file does not exist or is unreadable,
    returns `scan_enabled=False` and `targets=[]`.
    """
    default_policy: dict[str, Any] = {
        "scan_enabled": False,
        "targets": [],
        "exists": False,
    }
    if not policy_path.exists() or not policy_path.is_file():
        return default_policy
    try:
        size = policy_path.stat().st_size
        if size <= 0 or size > MAX_POLICY_BYTES:
            return default_policy
        raw = json.loads(policy_path.read_text(encoding="utf-8"))
    except Exception:
        return default_policy

    if not isinstance(raw, dict):
        return default_policy

    scan_enabled = raw.get("scan_enabled") is True
    targets: list[dict[str, str]] = []
    raw_targets = raw.get("targets")
    if isinstance(raw_targets, list):
        for entry in raw_targets[:MAX_TARGET_IPS]:
            if not isinstance(entry, dict):
                continue
            mac = _normalize_mac(entry.get("mac"))
            ip = _validate_private_ip(entry.get("ip"))
            if not mac and not ip:
                continue
            targets.append(
                {
                    "mac": mac or "",
                    "ip": ip or "",
                    "label": str(entry.get("label") or "")[:48],
                }
            )
    return {
        "scan_enabled": scan_enabled,
        "targets": targets,
        "exists": True,
    }


def _read_neighbor_mac_to_ip() -> dict[str, str]:
    """Read current MAC -> private IPv4 mappings from Linux neighbor table (unprivileged)."""
    mapping: dict[str, str] = {}
    ip_bin = shutil.which("ip")
    if not ip_bin:
        return mapping
    try:
        proc = subprocess.run(
            [ip_bin, "-4", "neigh", "show"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in proc.stdout.splitlines():
            m = NEIGH_LINE_RE.match(line.strip())
            if not m:
                continue
            ip = _validate_private_ip(m.group(1))
            mac = _normalize_mac(m.group(2))
            if ip and mac:
                mapping[mac] = ip
    except Exception:
        pass
    return mapping


def _read_radar_mac_to_ip(snapshot_path: Path) -> dict[str, str]:
    """Read optional MAC -> private IPv4 mappings from lan_radar read-only snapshot."""
    mapping: dict[str, str] = {}
    if not snapshot_path.exists() or not snapshot_path.is_file():
        return mapping
    try:
        if snapshot_path.stat().st_size > MAX_POLICY_BYTES:
            return mapping
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
        for dev in (raw.get("devices") or [])[:512]:
            if not isinstance(dev, dict):
                continue
            mac = _normalize_mac(dev.get("mac"))
            ip = _validate_private_ip(dev.get("ip"))
            if mac and ip:
                mapping[mac] = ip
    except Exception:
        pass
    return mapping


def resolve_target_ips(
    target_entries: list[dict[str, Any]],
    radar_snapshot_path: Path | None = None,
    neighbor_map: dict[str, str] | None = None,
) -> list[str]:
    """Resolve opt-in target devices (live MAC->IP first, stored IP fallback) into sorted RFC1918 IPs."""
    mac_to_ip: dict[str, str] = {}
    if radar_snapshot_path is not None:
        mac_to_ip.update(_read_radar_mac_to_ip(radar_snapshot_path))
    if neighbor_map is None:
        mac_to_ip.update(_read_neighbor_mac_to_ip())
    else:
        for k, v in neighbor_map.items():
            mac = _normalize_mac(k)
            ip = _validate_private_ip(v)
            if mac and ip:
                mac_to_ip[mac] = ip

    resolved: set[str] = set()
    for entry in target_entries[:MAX_TARGET_IPS]:
        if not isinstance(entry, dict):
            continue
        mac = _normalize_mac(entry.get("mac"))
        ip = _validate_private_ip(entry.get("ip"))
        if mac and mac in mac_to_ip:
            resolved.add(mac_to_ip[mac])
        elif ip:
            resolved.add(ip)

    return sorted(resolved, key=lambda s: ipaddress.IPv4Address(s))[:MAX_TARGET_IPS]


def detect_local_subnet() -> tuple[str, ipaddress.IPv4Network]:
    """Auto-detect the host's primary private IPv4 address and /24 (or narrower) subnet."""
    ip_bin = shutil.which("ip")
    if ip_bin:
        try:
            proc = subprocess.run(
                [ip_bin, "-4", "-o", "addr", "show", "scope", "global"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in proc.stdout.splitlines():
                match = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", line)
                if not match:
                    continue
                addr_str, prefix_str = match.group(1), match.group(2)
                iface = ipaddress.IPv4Interface(f"{addr_str}/{prefix_str}")
                if not iface.ip.is_private or iface.ip.is_loopback or iface.ip.is_link_local:
                    continue
                prefix = max(int(prefix_str), 24)
                net = validate_private_subnet(f"{iface.ip}/{prefix}")
                return str(iface.ip), net
        except Exception:
            pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        host_ip = sock.getsockname()[0]
    finally:
        sock.close()
    net = validate_private_subnet(f"{host_ip}/24")
    return host_ip, net


def compute_score_and_grade(findings: list[dict[str, Any]]) -> tuple[int, str]:
    """Compute 0-100 perimeter score and A-F grade from active findings."""
    penalty = 0
    for f in findings:
        sev = str(f.get("severity", "INFO")).upper()
        penalty += SEVERITY_PENALTY.get(sev, 0)
    score = max(0, min(100, 100 - penalty))
    if score >= 90:
        grade = "A"
    elif score >= 80:
        grade = "B"
    elif score >= 65:
        grade = "C"
    elif score >= 50:
        grade = "D"
    else:
        grade = "F"
    return score, grade


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    cleaned = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_ssl_expiry(script_output: str) -> datetime | None:
    match = re.search(
        r"Not valid after:\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:?\d{2})?)",
        script_output,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    return _parse_iso_dt(match.group(1).replace(" ", "T"))


def _service_summary(port_info: dict[str, Any]) -> str:
    parts = [
        str(port_info.get("service") or "").strip(),
        str(port_info.get("product") or "").strip(),
        str(port_info.get("version") or "").strip(),
    ]
    text = " ".join(p for p in parts if p).strip()
    return text or f"tcp/{port_info.get('port', '?')}"


def _make_finding(
    rule_id: str,
    severity: str,
    host_ip: str,
    hostname: str,
    port: int,
    service: str,
    title: str,
    summary: str,
    remediation: str,
) -> dict[str, Any]:
    return {
        "id": f"{rule_id}:{host_ip}:{port}",
        "rule_id": rule_id,
        "severity": severity,
        "host_ip": host_ip,
        "hostname": hostname,
        "port": int(port),
        "service": service[:64],
        "title": title[:80],
        "summary": summary[:200],
        "remediation": remediation[:200],
    }


def parse_nmap_xml(
    xml_text: str,
    now_utc: datetime | None = None,
    previous_report: dict[str, Any] | None = None,
    subnet: str = "",
    host_ip: str = "",
    target_ips: list[str] | None = None,
) -> dict[str, Any]:
    """Parse nmap `-oX -` XML output into a normalized ByteSloth perimeter report."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    target_set = {
        valid for ip in (target_ips or []) if (valid := _validate_private_ip(ip))
    }
    root = ET.fromstring(xml_text)

    prev_ports_by_ip: dict[str, set[int]] = {}
    has_prev_baseline = False
    if isinstance(previous_report, dict) and isinstance(previous_report.get("hosts"), list):
        has_prev_baseline = len(previous_report["hosts"]) > 0
        for h in previous_report["hosts"]:
            if not isinstance(h, dict):
                continue
            ip = str(h.get("ip") or "").strip()
            if not ip:
                continue
            ports_set: set[int] = set()
            for p in h.get("ports") or []:
                if isinstance(p, dict) and p.get("port") is not None:
                    try:
                        ports_set.add(int(p["port"]))
                    except (TypeError, ValueError):
                        pass
            prev_ports_by_ip[ip] = ports_set

    hosts: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    seen_finding_ids: set[str] = set()

    def add_finding(item: dict[str, Any]) -> None:
        fid = item["id"]
        if fid not in seen_finding_ids:
            seen_finding_ids.add(fid)
            findings.append(item)

    for host_el in root.findall("host"):
        status_el = host_el.find("status")
        if status_el is not None and status_el.attrib.get("state") != "up":
            continue

        ip_addr = ""
        for addr_el in host_el.findall("address"):
            if addr_el.attrib.get("addrtype") == "ipv4":
                ip_addr = str(addr_el.attrib.get("addr") or "").strip()
                break
        if not ip_addr or (target_set and ip_addr not in target_set):
            continue

        hostname = ""
        hostnames_el = host_el.find("hostnames")
        if hostnames_el is not None:
            hn_el = hostnames_el.find("hostname")
            if hn_el is not None:
                hostname = str(hn_el.attrib.get("name") or "").strip()

        open_ports: list[dict[str, Any]] = []
        ports_el = host_el.find("ports")
        if ports_el is not None:
            for port_el in ports_el.findall("port"):
                state_el = port_el.find("state")
                if state_el is None or state_el.attrib.get("state") != "open":
                    continue
                try:
                    port_num = int(port_el.attrib.get("portid", "0"))
                except ValueError:
                    continue
                proto = str(port_el.attrib.get("protocol") or "tcp").lower()
                svc_el = port_el.find("service")
                service_name = str(svc_el.attrib.get("name") or "").lower() if svc_el is not None else ""
                product = str(svc_el.attrib.get("product") or "").strip() if svc_el is not None else ""
                version = str(svc_el.attrib.get("version") or "").strip() if svc_el is not None else ""
                extrainfo = str(svc_el.attrib.get("extrainfo") or "").strip() if svc_el is not None else ""

                scripts: dict[str, str] = {}
                for script_el in port_el.findall("script"):
                    sid = str(script_el.attrib.get("id") or "").strip()
                    sout = str(script_el.attrib.get("output") or "").strip()
                    if sid:
                        scripts[sid] = sout

                port_record = {
                    "port": port_num,
                    "proto": proto,
                    "service": service_name,
                    "product": product,
                    "version": version,
                    "extrainfo": extrainfo,
                }
                open_ports.append(port_record)
                svc_label = _service_summary(port_record)
                host_label = hostname or ip_addr
                high_flagged_here = False

                # ---- HIGH RISK RULES ----
                if port_num == 23 or service_name == "telnet":
                    high_flagged_here = True
                    add_finding(
                        _make_finding(
                            "telnet_open",
                            "HIGH",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Cleartext Telnet open on {host_label}",
                            f"Port {port_num}/tcp ({svc_label}) exposes unencrypted remote login.",
                            "Disable Telnet and use SSH with key-based authentication.",
                        )
                    )

                if port_num == 21 or service_name == "ftp":
                    ftp_anon_out = scripts.get("ftp-anon", "")
                    high_flagged_here = True
                    if "anonymous ftp login allowed" in ftp_anon_out.lower():
                        add_finding(
                            _make_finding(
                                "ftp_anon",
                                "HIGH",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"Anonymous FTP open on {host_label}",
                                f"Port {port_num}/tcp allows unauthenticated anonymous FTP access.",
                                "Disable anonymous FTP immediately and switch to SFTP.",
                            )
                        )
                    else:
                        add_finding(
                            _make_finding(
                                "ftp_cleartext",
                                "HIGH",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"Cleartext FTP exposed on {host_label}",
                                f"Port {port_num}/tcp ({svc_label}) sends passwords in plain text.",
                                "Replace plain FTP with SFTP or disable the FTP service.",
                            )
                        )

                if port_num == 2375:
                    high_flagged_here = True
                    add_finding(
                        _make_finding(
                            "docker_unencrypted",
                            "HIGH",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Unencrypted Docker API on {host_label}",
                            "Port 2375/tcp exposes the Docker daemon without TLS auth (root equivalent).",
                            "Bind Docker to unix:///var/run/docker.sock or require mutual TLS on 2376.",
                        )
                    )

                if port_num == 6379 or service_name == "redis":
                    high_flagged_here = True
                    add_finding(
                        _make_finding(
                            "redis_exposed",
                            "HIGH",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Redis database exposed on {host_label}",
                            f"Port {port_num}/tcp ({svc_label}) is reachable across the local network.",
                            "Bind Redis to 127.0.0.1 and enable requirepass / ACLs.",
                        )
                    )

                if 5900 <= port_num <= 5905 or service_name == "vnc":
                    high_flagged_here = True
                    add_finding(
                        _make_finding(
                            "vnc_exposed",
                            "HIGH",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"VNC remote desktop exposed on {host_label}",
                            f"Port {port_num}/tcp ({svc_label}) exposes remote desktop access on LAN.",
                            "Disable VNC or tunnel it strictly over SSH / WireGuard.",
                        )
                    )

                if port_num == 5555 or "adb" in service_name:
                    high_flagged_here = True
                    add_finding(
                        _make_finding(
                            "adb_exposed",
                            "HIGH",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Android Debug Bridge exposed on {host_label}",
                            "Port 5555/tcp allows remote shell execution if left unauthenticated.",
                            "Turn off Wireless ADB / Network Debugging on the device.",
                        )
                    )

                ssl_out = scripts.get("ssl-cert", "")
                if ssl_out:
                    expiry = _extract_ssl_expiry(ssl_out)
                    if expiry is not None:
                        days_left = (expiry - now).total_seconds() / 86400.0
                        if days_left < 0:
                            high_flagged_here = True
                            add_finding(
                                _make_finding(
                                    "tls_expired",
                                    "HIGH",
                                    ip_addr,
                                    hostname,
                                    port_num,
                                    svc_label,
                                    f"Expired TLS certificate on {host_label}:{port_num}",
                                    f"Certificate expired on {expiry.strftime('%Y-%m-%d')} ({abs(int(days_left))}d ago).",
                                    "Renew the TLS certificate on this service.",
                                )
                            )
                        elif days_left <= 14:
                            add_finding(
                                _make_finding(
                                    "tls_expiring_soon",
                                    "MEDIUM",
                                    ip_addr,
                                    hostname,
                                    port_num,
                                    svc_label,
                                    f"TLS cert expiring soon on {host_label}:{port_num}",
                                    f"Certificate expires on {expiry.strftime('%Y-%m-%d')} ({max(0, int(days_left))}d left).",
                                    "Schedule TLS certificate renewal before expiration.",
                                )
                            )

                # ---- MEDIUM RISK RULES ----
                if port_num in {139, 445} or "smb" in service_name or "microsoft-ds" in service_name:
                    smb_out = scripts.get("smb-security-mode", "").lower()
                    if "guest" in smb_out or "nt lm 0.12" in smb_out or "smbv1" in smb_out:
                        high_flagged_here = True
                        add_finding(
                            _make_finding(
                                "smb_weak_auth",
                                "HIGH",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"Legacy SMB / guest access on {host_label}",
                                f"Port {port_num}/tcp reports legacy SMBv1 or guest access.",
                                "Disable SMBv1 and guest shares; enforce SMBv3 with signing.",
                            )
                        )
                    elif "disabled" in smb_out or "not required" in smb_out or port_num == 445:
                        add_finding(
                            _make_finding(
                                "smb_unsigned",
                                "MEDIUM",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"SMB file sharing without required signing on {host_label}",
                                f"Port {port_num}/tcp ({svc_label}) exposes SMB shares on the LAN.",
                                "Require SMB signing and restrict share access to authenticated users.",
                            )
                        )

                upnp_out = scripts.get("upnp-info", "")
                if upnp_out or port_num == 1900 or "upnp" in service_name:
                    add_finding(
                        _make_finding(
                            "upnp_exposed",
                            "MEDIUM",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"UPnP service exposed on {host_label}",
                            f"Port {port_num}/tcp advertises UPnP (can allow automatic port forwarding).",
                            "Disable UPnP on your router if not required by local devices.",
                        )
                    )

                ssh_out = scripts.get("ssh2-enum-algos", "").lower()
                if ssh_out:
                    found_weak = [tok for tok in WEAK_SSH_TOKENS if tok in ssh_out]
                    if found_weak:
                        add_finding(
                            _make_finding(
                                "weak_ssh_algos",
                                "MEDIUM",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"Weak SSH crypto algorithms on {host_label}",
                                f"SSH advertises legacy algorithms: {', '.join(found_weak[:3])}.",
                                "Update sshd_config to modern ed25519 / chacha20 / curve25519 ciphers.",
                            )
                        )

                if port_num in {80, 8080, 8081, 8888, 8000} and service_name in {"http", "http-proxy", ""}:
                    title_out = scripts.get("http-title", "").strip()
                    title_low = title_out.lower()
                    if any(kw in title_low for kw in HTTP_ADMIN_KEYWORDS):
                        add_finding(
                            _make_finding(
                                "http_admin_cleartext",
                                "MEDIUM",
                                ip_addr,
                                hostname,
                                port_num,
                                svc_label,
                                f"Plain HTTP admin UI on {host_label}:{port_num}",
                                f"Unencrypted HTTP page '{title_out[:60]}' reachable on port {port_num}.",
                                "Serve admin dashboards over HTTPS or allowlist if LAN-only and trusted.",
                            )
                        )

                if port_num == 1883 or service_name == "mqtt":
                    add_finding(
                        _make_finding(
                            "mqtt_cleartext",
                            "MEDIUM",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Unencrypted MQTT broker on {host_label}",
                            "Port 1883/tcp serves MQTT without TLS encryption.",
                            "Enable MQTT over TLS (8883) and require username/password auth.",
                        )
                    )

                if port_num in {3306, 5432} or service_name in {"mysql", "postgresql"}:
                    add_finding(
                        _make_finding(
                            "db_port_exposed",
                            "MEDIUM",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"Database port exposed on {host_label}:{port_num}",
                            f"Port {port_num}/tcp ({svc_label}) is reachable from the LAN.",
                            "Bind databases to localhost or restrict access with firewall rules.",
                        )
                    )

                if (
                    has_prev_baseline
                    and not high_flagged_here
                    and ip_addr in prev_ports_by_ip
                    and port_num not in prev_ports_by_ip[ip_addr]
                ):
                    add_finding(
                        _make_finding(
                            "new_port_opened",
                            "MEDIUM",
                            ip_addr,
                            hostname,
                            port_num,
                            svc_label,
                            f"New open port on {host_label}: {port_num}/tcp",
                            f"Port {port_num}/tcp ({svc_label}) was not open in the previous audit.",
                            "Verify this new service is expected or close the port / allowlist it.",
                        )
                    )

        hostscript_el = host_el.find("hostscript")
        if hostscript_el is not None:
            for script_el in hostscript_el.findall("script"):
                sid = str(script_el.attrib.get("id") or "").strip()
                sout = str(script_el.attrib.get("output") or "").lower()
                host_label = hostname or ip_addr
                if sid == "smb-security-mode":
                    if "guest" in sout or "nt lm 0.12" in sout or "smbv1" in sout:
                        add_finding(
                            _make_finding(
                                "smb_weak_auth",
                                "HIGH",
                                ip_addr,
                                hostname,
                                445,
                                "smb",
                                f"Legacy SMB / guest access on {host_label}",
                                "Host SMB service reports legacy SMBv1 or guest account access.",
                                "Disable SMBv1 and guest shares; enforce SMBv3 with signing.",
                            )
                        )
                    elif "disabled" in sout or "not required" in sout:
                        add_finding(
                            _make_finding(
                                "smb_unsigned",
                                "MEDIUM",
                                ip_addr,
                                hostname,
                                445,
                                "smb",
                                f"SMB signing not required on {host_label}",
                                "Host SMB service allows unsigned sessions on the local network.",
                                "Require SMB message signing in your NAS/Samba configuration.",
                            )
                        )

        hosts.append(
            {
                "ip": ip_addr,
                "hostname": hostname,
                "open_port_count": len(open_ports),
                "ports": open_ports,
            }
        )

    findings.sort(
        key=lambda f: (
            SEVERITY_RANK.get(f["severity"], 9),
            f["host_ip"],
            int(f["port"]),
            f["rule_id"],
        )
    )
    hosts.sort(key=lambda h: ipaddress.IPv4Address(h["ip"]))

    score, grade = compute_score_and_grade(findings)
    counts = {
        "hosts_up": len(hosts),
        "open_ports": sum(h["open_port_count"] for h in hosts),
        "high": sum(1 for f in findings if f["severity"] == "HIGH"),
        "medium": sum(1 for f in findings if f["severity"] == "MEDIUM"),
        "info": sum(1 for f in findings if f["severity"] == "INFO"),
    }

    clean_targets = sorted(
        {ip for ip in (target_ips or []) if _validate_private_ip(ip)},
        key=lambda s: ipaddress.IPv4Address(s),
    )

    return {
        "version": 1,
        "scanner": "nmap",
        "scanned_at": now.isoformat(),
        "host_ip": host_ip,
        "subnet": subnet,
        "target_ips": clean_targets,
        "target_count": len(clean_targets),
        "score": score,
        "grade": grade,
        "counts": counts,
        "findings": findings,
        "hosts": hosts,
    }


def _atomic_write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    data = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    tmp_path.write_text(data, encoding="utf-8")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, path)


def build_nmap_command(
    nmap_bin: str,
    target_ips: list[str],
    top_ports: int = DEFAULT_TOP_PORTS,
    scripts: str = DEFAULT_NSE_SCRIPTS,
) -> list[str]:
    """Construct the unprivileged nmap argv list for explicit RFC1918 target IPs (shell=False)."""
    valid_targets = sorted(
        {ip for ip in (target_ips or []) if _validate_private_ip(ip)},
        key=lambda s: ipaddress.IPv4Address(s),
    )[:MAX_TARGET_IPS]
    if not valid_targets:
        raise ValueError("Refusing to build nmap command with zero valid private target IPs.")

    cmd = [
        nmap_bin,
        "-sT",
        "-sV",
        "--version-light",
        "--top-ports",
        str(max(10, min(1000, int(top_ports)))),
        "--script",
        scripts,
        "-T3",
        "--max-retries",
        "1",
        "--host-timeout",
        "45s",
        "--open",
        "-oX",
        "-",
        *valid_targets,
    ]
    return cmd


def run_nmap_scan(
    target_ips: list[str],
    top_ports: int = DEFAULT_TOP_PORTS,
    scripts: str = DEFAULT_NSE_SCRIPTS,
    timeout_seconds: int = 360,
) -> str:
    """Execute unprivileged nmap TCP-connect + version + passive NSE scan against target IPs, returning XML."""
    nmap_bin = shutil.which("nmap")
    if not nmap_bin:
        raise RuntimeError(
            "nmap is not installed. Install it with: sudo apt-get update && sudo apt-get install -y nmap"
        )

    cmd = build_nmap_command(
        nmap_bin=nmap_bin,
        target_ips=target_ips,
        top_ports=top_ports,
        scripts=scripts,
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode != 0 and "<nmaprun" not in proc.stdout:
        stderr = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"nmap failed (exit {proc.returncode}): {stderr}")
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ByteSloth unprivileged local LAN security audit probe (nmap -sT)."
    )
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Output JSON report path.")
    parser.add_argument("--policy", default=DEFAULT_POLICY, help="Admin kill-switch & opt-in target policy JSON path.")
    parser.add_argument(
        "--radar-snapshot",
        default=DEFAULT_RADAR_SNAPSHOT,
        help="Optional read-only lan_radar snapshot path for MAC->IP target resolution.",
    )
    parser.add_argument(
        "--targets",
        default="",
        help="Optional comma-separated private RFC1918 IPv4 addresses for manual CLI debugging.",
    )
    parser.add_argument("--subnet", default="", help="Optional metadata label (unused for target selection).")
    parser.add_argument("--top-ports", type=int, default=DEFAULT_TOP_PORTS, help="Top TCP ports to scan.")
    parser.add_argument("--timeout", type=int, default=360, help="Max scan duration in seconds.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the Admin Dashboard kill switch for manual CLI debugging.",
    )
    args = parser.parse_args(argv)

    policy = load_policy(Path(args.policy))
    if not args.force and not policy["scan_enabled"]:
        reason = "policy file missing" if not policy["exists"] else "scan_enabled=false"
        print(f"[sloth-guard] Kill switch active ({reason}); skipping nmap scan (0 packets sent).")
        return 0

    if args.targets.strip():
        raw_parts = [p.strip() for p in args.targets.split(",") if p.strip()]
        target_ips = sorted(
            {ip for raw in raw_parts if (ip := _validate_private_ip(raw))},
            key=lambda s: ipaddress.IPv4Address(s),
        )[:MAX_TARGET_IPS]
        if not target_ips:
            raise ValueError("No valid RFC1918 private IPv4 addresses in --targets.")
    else:
        target_ips = resolve_target_ips(
            policy["targets"],
            radar_snapshot_path=Path(args.radar_snapshot),
        )

    if not target_ips:
        print("[sloth-guard] No scan targets configured; skipping nmap scan (0 packets sent).")
        return 0

    host_ip = ""
    subnet_str = str(args.subnet or "").strip()
    try:
        host_ip, det_net = detect_local_subnet()
        if not subnet_str:
            subnet_str = str(det_net)
    except Exception:
        pass

    output_path = Path(args.output)
    prev_report = None
    if output_path.exists():
        try:
            prev_report = json.loads(output_path.read_text(encoding="utf-8"))
        except Exception:
            prev_report = None

    xml_text = run_nmap_scan(
        target_ips=target_ips,
        top_ports=args.top_ports,
        timeout_seconds=args.timeout,
    )
    report = parse_nmap_xml(
        xml_text=xml_text,
        now_utc=datetime.now(timezone.utc),
        previous_report=prev_report,
        subnet=subnet_str,
        host_ip=host_ip,
        target_ips=target_ips,
    )
    _atomic_write_report(output_path, report)
    print(
        f"[sloth-guard] Audited targets={report['target_count']}: "
        f"{report['counts']['hosts_up']} hosts, {report['counts']['open_ports']} open ports, "
        f"grade={report['grade']} ({report['score']}/100), "
        f"high={report['counts']['high']}, medium={report['counts']['medium']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[sloth-guard] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
