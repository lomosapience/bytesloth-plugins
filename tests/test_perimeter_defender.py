"""Unit tests for Home Perimeter Defender (`perimeter_defender`) and `lan_radar` opt-in scan targets."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from app.core.plugin_base import PluginManifest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_DIR = REPO_ROOT / "plugins" / "perimeter_defender"
RADAR_DIR = REPO_ROOT / "plugins" / "lan_radar"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_guard_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((GUARD_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    mod = _load_module("test_perimeter_defender_provider", GUARD_DIR / "provider.py")
    return mod.Plugin(manifest=manifest, plugin_dir=GUARD_DIR)


def _load_radar_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((RADAR_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    mod = _load_module("test_lan_radar_provider_excl", RADAR_DIR / "provider.py")
    return mod.Plugin(manifest=manifest, plugin_dir=RADAR_DIR)


def _load_audit_script():
    return _load_module(
        "test_sloth_perimeter_audit",
        GUARD_DIR / "scripts" / "sloth_perimeter_audit.py",
    )


SAMPLE_NMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<nmaprun scanner="nmap" args="nmap -sT -sV ...">
  <host>
    <status state="up" reason="conn-refused"/>
    <address addr="192.168.0.1" addrtype="ipv4"/>
    <hostnames><hostname name="router.lan" type="PTR"/></hostnames>
    <ports>
      <port protocol="tcp" portid="80">
        <state state="open" reason="syn-ack"/>
        <service name="http" product="lighttpd" version="1.4"/>
        <script id="http-title" output="TP-Link Router Admin Login"/>
      </port>
      <port protocol="tcp" portid="1900">
        <state state="open" reason="syn-ack"/>
        <service name="upnp"/>
        <script id="upnp-info" output="InternetGatewayDevice:1"/>
      </port>
      <port protocol="tcp" portid="443">
        <state state="open" reason="syn-ack"/>
        <service name="https"/>
        <script id="ssl-cert" output="Subject: commonName=router.lan&#10;Not valid after: 2025-01-01T00:00:00"/>
      </port>
    </ports>
  </host>
  <host>
    <status state="up" reason="syn-ack"/>
    <address addr="192.168.0.44" addrtype="ipv4"/>
    <hostnames><hostname name="oldcam.lan" type="PTR"/></hostnames>
    <ports>
      <port protocol="tcp" portid="23">
        <state state="open" reason="syn-ack"/>
        <service name="telnet" product="BusyBox telnetd"/>
      </port>
      <port protocol="tcp" portid="21">
        <state state="open" reason="syn-ack"/>
        <service name="ftp" product="vsftpd"/>
        <script id="ftp-anon" output="Anonymous FTP login allowed (FTP code 230)"/>
      </port>
      <port protocol="tcp" portid="22">
        <state state="open" reason="syn-ack"/>
        <service name="ssh" product="Dropbear"/>
        <script id="ssh2-enum-algos" output="kex_algorithms: diffie-hellman-group1-sha1"/>
      </port>
    </ports>
    <hostscript>
      <script id="smb-security-mode" output="account_used: guest&#10;message_signing: disabled"/>
    </hostscript>
  </host>
  <host>
    <status state="up" reason="syn-ack"/>
    <address addr="192.168.0.50" addrtype="ipv4"/>
    <hostnames><hostname name="work-laptop.lan" type="PTR"/></hostnames>
    <ports>
      <port protocol="tcp" portid="2375">
        <state state="open" reason="syn-ack"/>
        <service name="docker"/>
      </port>
    </ports>
  </host>
</nmaprun>
"""


def test_audit_subnet_validation_strict_rfc1918() -> None:
    audit = _load_audit_script()
    assert str(audit.validate_private_subnet("192.168.0.28/24")) == "192.168.0.0/24"
    assert str(audit.validate_private_subnet("10.0.5.0/24")) == "10.0.5.0/24"

    with pytest.raises(ValueError):
        audit.validate_private_subnet("8.8.8.0/24")
    with pytest.raises(ValueError):
        audit.validate_private_subnet("127.0.0.0/24")
    with pytest.raises(ValueError):
        audit.validate_private_subnet("10.0.0.0/8")


def test_audit_kill_switch_blocks_nmap_when_missing_or_false(tmp_path: Path, monkeypatch) -> None:
    audit = _load_audit_script()
    called = False

    def fake_run(*args, **kwargs):
        nonlocal called
        called = True
        return "<nmaprun/>"

    monkeypatch.setattr(audit, "run_nmap_scan", fake_run)

    # 1. Missing policy.json -> safe-by-default PAUSED, exit 0, zero nmap calls
    policy_path = tmp_path / "policy.json"
    out_path = tmp_path / "report.json"
    rc = audit.main(["--output", str(out_path), "--policy", str(policy_path)])
    assert rc == 0
    assert not called
    assert not out_path.exists()

    # 2. Explicit scan_enabled=false -> PAUSED, exit 0, zero nmap calls
    policy_path.write_text(json.dumps({"version": 2, "scan_enabled": False, "targets": []}), encoding="utf-8")
    rc = audit.main(["--output", str(out_path), "--policy", str(policy_path)])
    assert rc == 0
    assert not called
    assert not out_path.exists()

    # 3. Armed scan_enabled=true with empty targets -> skipped, exit 0, zero nmap calls
    policy_path.write_text(json.dumps({"version": 2, "scan_enabled": True, "targets": []}), encoding="utf-8")
    rc = audit.main(["--output", str(out_path), "--policy", str(policy_path)])
    assert rc == 0
    assert not called
    assert not out_path.exists()


def test_audit_xml_parsing_risks_targets_and_new_ports(tmp_path: Path) -> None:
    audit = _load_audit_script()
    now = datetime(2026, 12, 16, 3, 30, tzinfo=timezone.utc)

    # Resolve target IPs via live MAC->IP without keeping stale old IP, falling back to stored IP if MAC unseen
    snap = tmp_path / "snapshot.json"
    snap.write_text(
        json.dumps(
            {
                "devices": [
                    {"mac": "aa:bb:cc:dd:ee:01", "ip": "192.168.0.1"},
                    {"mac": "aa:bb:cc:dd:ee:44", "ip": "192.168.0.44"},
                ]
            }
        ),
        encoding="utf-8",
    )
    target_ips = audit.resolve_target_ips(
        [
            {"mac": "aa:bb:cc:dd:ee:01", "ip": "192.168.0.99", "label": "Router"},
            {"mac": "aa:bb:cc:dd:ee:44", "ip": "192.168.0.44", "label": "Old Cam"},
            {"mac": "11:22:33:44:55:66", "ip": "8.8.8.8", "label": "Public IP rejected"},
            {"mac": "", "ip": "192.168.0.10", "label": "Static NAS"},
        ],
        radar_snapshot_path=snap,
        neighbor_map={},
    )
    # Note: Router resolved to live DHCP 192.168.0.1 (NOT stale .99); public 8.8.8.8 dropped
    assert target_ips == ["192.168.0.1", "192.168.0.10", "192.168.0.44"]

    cmd = audit.build_nmap_command("/usr/bin/nmap", target_ips)
    assert "--exclude" not in cmd
    assert "192.168.0.0/24" not in cmd
    assert cmd[-3:] == ["192.168.0.1", "192.168.0.10", "192.168.0.44"]
    assert "-sT" in cmd

    with pytest.raises(ValueError):
        audit.build_nmap_command("/usr/bin/nmap", [])
    with pytest.raises(ValueError):
        audit.build_nmap_command("/usr/bin/nmap", ["8.8.8.8"])

    # Parse XML with only router + oldcam in target_ips -> unrequested host .50 (docker) must NOT appear
    report = audit.parse_nmap_xml(
        SAMPLE_NMAP_XML,
        now_utc=now,
        subnet="192.168.0.0/24",
        host_ip="192.168.0.28",
        target_ips=["192.168.0.1", "192.168.0.44"],
    )
    assert report["target_count"] == 2
    assert report["counts"]["hosts_up"] == 2
    rules = {f["rule_id"] for f in report["findings"]}
    assert "telnet_open" in rules
    assert "ftp_anon" in rules
    assert "tls_expired" in rules
    assert "smb_weak_auth" in rules
    assert "upnp_exposed" in rules
    assert "weak_ssh_algos" in rules
    assert "http_admin_cleartext" in rules
    assert "docker_unencrypted" not in rules  # non-target host filtered out!
    assert report["grade"] == "F"

    # Diff against previous report to verify newly opened port detection
    prev = {
        "hosts": [
            {"ip": "192.168.0.10", "ports": [{"port": 22}]},
        ]
    }
    xml_new_port = """<?xml version="1.0"?>
    <nmaprun>
      <host>
        <status state="up"/>
        <address addr="192.168.0.10" addrtype="ipv4"/>
        <ports>
          <port protocol="tcp" portid="22"><state state="open"/><service name="ssh"/></port>
          <port protocol="tcp" portid="9090"><state state="open"/><service name="zeus-admin"/></port>
        </ports>
      </host>
    </nmaprun>"""
    diff_report = audit.parse_nmap_xml(
        xml_new_port,
        now_utc=now,
        previous_report=prev,
        subnet="192.168.0.0/24",
        target_ips=["192.168.0.10"],
    )
    assert any(f["rule_id"] == "new_port_opened" and f["port"] == 9090 for f in diff_report["findings"])


def test_lan_radar_targets_sync_to_perimeter_defender_and_kill_switch(tmp_path: Path) -> None:
    radar = _load_radar_plugin()
    guard = _load_guard_plugin()
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)

    policy_path = tmp_path / "guard_control" / "policy.json"
    radar_snap = tmp_path / "snapshot.json"
    radar_snap.write_text(
        json.dumps(
            {
                "version": 1,
                "scanned_at": now.isoformat(),
                "host_ip": "192.168.0.28",
                "subnet": "192.168.0.0/24",
                "devices": [
                    {"ip": "192.168.0.28", "mac": "dc:a6:32:00:00:01", "hostname": "crazysloth", "is_self": True},
                    {"ip": "192.168.0.50", "mac": "aa:bb:cc:dd:ee:50", "hostname": "Home-NAS", "is_self": False},
                ],
            }
        ),
        encoding="utf-8",
    )
    radar_cfg = {
        "snapshot_path": str(radar_snap),
        "state_path": str(tmp_path / "radar_state.json"),
        "guard_policy_path": str(policy_path),
    }
    guard_cfg = {
        "report_path": str(tmp_path / "report.json"),
        "state_path": str(tmp_path / "guard_state.json"),
        "guard_policy_path": str(policy_path),
        "stale_report_hours": 36,
    }

    # 1. Seed radar state & opt-in Home-NAS via toggle_nmap_target
    radar.get_ui_state(now, radar_cfg)
    res = radar.handle_action(
        "toggle_nmap_target",
        {"mac": "aa:bb:cc:dd:ee:50", "include": True},
        now,
        radar_cfg,
    )
    assert "Added" in res["message"]
    assert policy_path.exists()
    # Must be world-readable (0644) so unprivileged host user `sloth-guard` can read it
    mode = stat.S_IMODE(policy_path.stat().st_mode)
    assert mode == 0o644

    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    assert policy["version"] == 2
    assert policy["scan_enabled"] is False  # Still safe-by-default PAUSED!
    assert len(policy["targets"]) == 1
    assert policy["targets"][0]["mac"] == "aa:bb:cc:dd:ee:50"

    # Radar UI shows SCAN TARGET tag
    nas_card = [i for i in res["view"]["left_items"] if i["id"] == "aa:bb:cc:dd:ee:50"][0]
    assert any(t["text"] == "SCAN TARGET" for t in nas_card["tags"])

    # 2. Perimeter Guard UI shows KILL SWITCH ACTIVE + the opted-in target from Home Radar
    assert guard.manifest.ui_panel is not None
    assert guard.manifest.ui_panel.type == "custom_page"
    assert (GUARD_DIR / "ui" / "index.html").is_file()
    g_view = guard.get_ui_state(now, guard_cfg)
    assert g_view["badge"] == "OFF"
    assert "PAUSED" in g_view["banner"]["text"]
    assert g_view["banner"]["action"]["name"] == "set_kill_switch"
    assert any(item["id"] == "nmap_targets" for item in g_view["right_items"])
    assert len(g_view["custom_data"]["targets"]) == 1

    # 3. Direct add_target / remove_target + private IP validation in Perimeter Guard
    with pytest.raises(ValueError):
        guard.add_target(ip="8.8.8.8", label="Public DNS", now=now, settings=guard_cfg)

    added = guard.handle_action(
        "add_target",
        {"ip": "192.168.0.1", "label": "Home Router"},
        now,
        guard_cfg,
    )
    assert len(added["view"]["custom_data"]["targets"]) == 2

    removed = guard.handle_action(
        "remove_target",
        {"key": "192.168.0.1"},
        now,
        guard_cfg,
    )
    assert len(removed["view"]["custom_data"]["targets"]) == 1

    # 4. Flip Kill Switch ON from Perimeter Guard
    armed = guard.handle_action("set_kill_switch", {"enabled": True}, now, guard_cfg)
    assert "ARMED" in armed["view"]["banner"]["text"]
    assert json.loads(policy_path.read_text(encoding="utf-8"))["scan_enabled"] is True

    # 5. Dormant when report file absent
    assert asyncio.run(guard.fetch_context(now, guard_cfg)) is None


def test_perimeter_defender_alert_allowlist_and_patched_celebration(tmp_path: Path) -> None:
    guard = _load_guard_plugin()
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    report_path = tmp_path / "report.json"
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps({"version": 2, "scan_enabled": True, "targets": []}), encoding="utf-8")

    cfg = {
        "report_path": str(report_path),
        "state_path": str(tmp_path / "guard_state.json"),
        "guard_policy_path": str(policy_path),
        "event_display_minutes": 10,
        "stale_report_hours": 36,
    }

    # Day 1 report: 1 HIGH Telnet finding + 1 MEDIUM HTTP admin finding
    day1 = {
        "version": 1,
        "scanner": "nmap",
        "scanned_at": t0.isoformat(),
        "subnet": "192.168.0.0/24",
        "counts": {"hosts_up": 2, "open_ports": 2, "high": 1, "medium": 1, "info": 0},
        "findings": [
            {
                "id": "telnet_open:192.168.0.44:23",
                "rule_id": "telnet_open",
                "severity": "HIGH",
                "host_ip": "192.168.0.44",
                "hostname": "oldcam",
                "port": 23,
                "service": "telnet",
                "title": "Cleartext Telnet open on oldcam",
                "summary": "Port 23/tcp exposes unencrypted login.",
                "remediation": "Disable Telnet.",
            },
            {
                "id": "http_admin_cleartext:192.168.0.1:80",
                "rule_id": "http_admin_cleartext",
                "severity": "MEDIUM",
                "host_ip": "192.168.0.1",
                "hostname": "router",
                "port": 80,
                "service": "http",
                "title": "Plain HTTP admin UI on router:80",
                "summary": "Unencrypted HTTP admin page.",
                "remediation": "Use HTTPS or allowlist.",
            },
        ],
        "hosts": [],
    }
    report_path.write_text(json.dumps(day1), encoding="utf-8")

    # Fetch triggers critical_alert
    ctx = asyncio.run(guard.fetch_context(t0 + timedelta(minutes=1), cfg))
    assert ctx is not None
    assert ctx.triggers_costume is True
    assert ctx.preferred_emotion == "critical_alert"
    assert ctx.badge == "SEC ALERT"

    # Allowlist the router HTTP admin finding -> score improves from 65 (C) to 75 (C), 1 active left
    res = guard.handle_action(
        "allowlist",
        {
            "finding_id": "http_admin_cleartext:192.168.0.1:80",
            "title": "Plain HTTP admin UI on router:80",
            "host_ip": "192.168.0.1",
            "port": 80,
            "severity": "MEDIUM",
        },
        t0 + timedelta(minutes=2),
        cfg,
    )
    assert len(res["view"]["left_items"]) == 1
    assert any(r["id"] == "http_admin_cleartext:192.168.0.1:80" for r in res["view"]["right_items"])

    # Day 2 report: Telnet is patched & closed! Only the allowlisted router HTTP remains -> shield_patched!
    t1 = t0 + timedelta(hours=24)
    day2 = dict(day1)
    day2["scanned_at"] = t1.isoformat()
    day2["findings"] = [day1["findings"][1]]
    report_path.write_text(json.dumps(day2), encoding="utf-8")

    ctx2 = asyncio.run(guard.fetch_context(t1 + timedelta(minutes=1), cfg))
    assert ctx2 is not None
    assert ctx2.triggers_costume is True
    assert ctx2.preferred_emotion == "shield_patched"
    assert ctx2.badge == "PATCHED"
    assert ctx2.ambient_data["perimeter_grade"] == "A"
    assert ctx2.ambient_data["perimeter_score"] == 100

    # After 15 minutes, event expires and plugin drops to quiet ambient mode (triggers_costume=False)
    ctx3 = asyncio.run(guard.fetch_context(t1 + timedelta(minutes=15), cfg))
    assert ctx3 is not None
    assert ctx3.triggers_costume is False
    assert ctx3.ambient_data["perimeter_grade"] == "A"

    # Stale report (> 36h old) -> dormant (None)
    assert asyncio.run(guard.fetch_context(t1 + timedelta(hours=40), cfg)) is None


def test_plugin_ui_copy_buttons_include_http_and_iframe_fallbacks() -> None:
    for ui_path in (GUARD_DIR / "ui" / "index.html", RADAR_DIR / "ui" / "index.html"):
        html = ui_path.read_text(encoding="utf-8")
        assert 'document.execCommand("copy")' in html
        assert 'type: "bytesloth:copy"' in html
        assert "selectCodeText" in html
        assert 'setAttribute("readonly"' not in html
