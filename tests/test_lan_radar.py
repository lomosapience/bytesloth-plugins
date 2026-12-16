"""Unit tests for the real `lan_radar` plugin state machine and security checks."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "lan_radar"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_lan_radar_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def _write_snapshot(path: Path, scanned_at: datetime, devices: list[dict]) -> None:
    payload = {
        "version": 1,
        "scanned_at": scanned_at.isoformat(),
        "host_ip": "192.168.0.28",
        "subnet": "192.168.0.0/24",
        "devices": devices,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_dormant_when_snapshot_missing_or_stale_or_oversized(tmp_path: Path) -> None:
    plugin = _load_plugin()
    now = datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)
    snap = tmp_path / "snapshot.json"
    state_file = tmp_path / "state.json"
    cfg = {
        "snapshot_path": str(snap),
        "state_path": str(state_file),
        "stale_snapshot_minutes": 10,
    }

    # 1. Missing snapshot -> completely dormant
    assert asyncio.run(plugin.fetch_context(now, cfg)) is None
    dash = plugin.get_dashboard_state(now, cfg)
    assert dash["scanner_status"] == "not_configured"

    # 2. Stale snapshot (20 min old) -> dormant
    _write_snapshot(snap, now - timedelta(minutes=20), [{"ip": "192.168.0.1", "mac": "00:11:22:33:44:55"}])
    assert asyncio.run(plugin.fetch_context(now, cfg)) is None
    assert plugin.get_dashboard_state(now, cfg)["scanner_status"] == "stale"

    # 3. Oversized snapshot (> 256 KB) -> rejected safely
    snap.write_text("x" * (260 * 1024), encoding="utf-8")
    assert asyncio.run(plugin.fetch_context(now, cfg)) is None
    assert plugin.get_dashboard_state(now, cfg)["scanner_status"] == "invalid"


def test_baseline_newcomer_friend_arrival_departure_and_multidevice(tmp_path: Path) -> None:
    plugin = _load_plugin()
    t0 = datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)
    snap = tmp_path / "snapshot.json"
    state_file = tmp_path / "state.json"
    cfg = {
        "snapshot_path": str(snap),
        "state_path": str(state_file),
        "alert_newcomers": True,
        "use_arp_for_friends": True,
        "away_grace_minutes": 12,
        "event_display_minutes": 10,
        "stale_snapshot_minutes": 10,
    }

    router = {"ip": "192.168.0.1", "mac": "00:1d:0f:aa:bb:cc", "hostname": "router", "is_self": False}
    sergei_phone = {"ip": "192.168.0.31", "mac": "14:10:9f:11:22:33", "hostname": "Sergeis-iPhone", "is_self": False}
    sergei_mac = {"ip": "192.168.0.32", "mac": "a4:5e:60:44:55:66", "hostname": "Sergeis-MacBook", "is_self": False}
    guest = {"ip": "192.168.0.45", "mac": "34:23:ba:99:88:77", "hostname": "GuestPhone", "is_self": False}

    # First scan seeds baseline silently (no newcomer spam!)
    _write_snapshot(snap, t0, [router, sergei_phone, sergei_mac])
    assert asyncio.run(plugin.fetch_context(t0, cfg)) is None

    # User follows BOTH of Sergei's devices under friend name "Sergei"
    plugin.follow_as_friend(sergei_phone["mac"], "Sergei", "Sergeis-iPhone", now=t0, settings=cfg)
    dash = plugin.follow_as_friend(sergei_mac["mac"], "Sergei", "Sergeis-MacBook", now=t0, settings=cfg)
    assert dash["counts"]["friends_total"] == 1
    assert dash["counts"]["friends_home"] == 1
    # Following already-online devices must not falsely trigger a welcome greeting
    assert asyncio.run(plugin.fetch_context(t0 + timedelta(seconds=30), cfg)) is None

    # Unknown newcomer joins -> immediate newcomer alert!
    t1 = t0 + timedelta(minutes=2)
    _write_snapshot(snap, t1, [router, sergei_phone, sergei_mac, guest])
    ctx_new = asyncio.run(plugin.fetch_context(t1, cfg))
    assert ctx_new is not None
    assert ctx_new.preferred_emotion == "newcomer"
    assert ctx_new.badge == "NEWCOMER"
    assert "GuestPhone" in ctx_new.info_line

    # Marking newcomer as known immediately clears the active newcomer banner
    plugin.mark_known(guest["mac"], now=t1, settings=cfg)
    assert asyncio.run(plugin.fetch_context(t1 + timedelta(seconds=10), cfg)) is None

    # Multi-device check: Sergei's iPhone disappears for 20 min, MacBook still online -> stays HOME
    t2 = t0 + timedelta(minutes=25)
    _write_snapshot(snap, t2, [router, sergei_mac])
    assert asyncio.run(plugin.fetch_context(t2, cfg)) is None

    # Now BOTH of Sergei's devices disappear:
    # After 5 min (< 12 min grace) -> still HOME (prevents sleeping-phone flapping!)
    t3 = t2 + timedelta(minutes=5)
    _write_snapshot(snap, t3, [router])
    assert asyncio.run(plugin.fetch_context(t3, cfg)) is None

    # After 13 min (>= 12 min grace) -> triggers See You Later!
    t4 = t2 + timedelta(minutes=13)
    _write_snapshot(snap, t4, [router])
    ctx_bye = asyncio.run(plugin.fetch_context(t4, cfg))
    assert ctx_bye is not None
    assert ctx_bye.preferred_emotion == "see_you_later"
    assert ctx_bye.info_line == "BYE: Sergei"

    # Sergei returns home -> IMMEDIATE Welcome Home greeting!
    t5 = t4 + timedelta(minutes=30)
    _write_snapshot(snap, t5, [router, sergei_phone])
    ctx_home = asyncio.run(plugin.fetch_context(t5, cfg))
    assert ctx_home is not None
    assert ctx_home.preferred_emotion == "welcome_home"
    assert ctx_home.info_line == "HOME: Sergei"
    assert ctx_home.event_signature.startswith("radar:home:sergei:")

    # Verify generic declarative UI & Action bridge (`get_ui_state` + `handle_action`)
    assert plugin.manifest.ui_panel is not None
    assert plugin.manifest.ui_panel.type == "two_column_tracker"
    ui = plugin.get_ui_state(t5, cfg)
    assert ui["status_tone"] == "ok"
    assert ui["show_setup_guide"] is False
    assert ui["banner"] is not None
    assert "Welcome Home, Sergei" in ui["banner"]["text"]

    dismiss_res = plugin.handle_action("dismiss", {}, t5, cfg)
    assert dismiss_res["view"]["banner"] is None

    unfollow_res = plugin.handle_action("unfollow", {"mac": sergei_phone["mac"]}, t5, cfg)
    assert "Unfollowed" in unfollow_res["message"]

    follow_res = plugin.handle_action(
        "follow",
        {"mac": sergei_phone["mac"], "friend_name": "Sergei", "device_label": "Sergeis-iPhone"},
        t5,
        cfg,
    )
    assert follow_res["message"] == "Now following Sergei!"
    assert any(item["title"] == "Sergei" for item in follow_res["view"]["right_items"])


def test_hybrid_location_presence_webhook_and_no_arp_flapping(tmp_path: Path) -> None:
    import pytest

    plugin = _load_plugin()
    t0 = datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc)
    snap = tmp_path / "missing_snapshot.json"
    state_file = tmp_path / "state.json"
    cfg = {
        "snapshot_path": str(snap),
        "state_path": str(state_file),
        "webhook_token": "topsecret123",
        "use_arp_for_friends": False,
        "event_display_minutes": 3,
    }

    # Wrong token is rejected
    with pytest.raises(ValueError, match="Invalid webhook token"):
        plugin.handle_action(
            "presence",
            {"person": "Sergei", "state": "home", "token": "wrong"},
            t0,
            cfg,
        )

    # Valid GPS arrival triggers Welcome Home immediately (even without a LAN snapshot!)
    res_home = plugin.handle_action(
        "presence",
        {"person": "Sergei", "state": "home", "token": "topsecret123"},
        t0,
        cfg,
    )
    assert "Welcome home" in res_home["message"]
    ctx_home = asyncio.run(plugin.fetch_context(t0 + timedelta(seconds=10), cfg))
    assert ctx_home is not None
    assert ctx_home.preferred_emotion == "welcome_home"
    assert ctx_home.info_line == "HOME: Sergei"
    assert ctx_home.live_poll_seconds == 15

    # Valid GPS departure triggers See You Later immediately
    t1 = t0 + timedelta(minutes=20)
    res_away = plugin.handle_action(
        "presence",
        {"person": "Sergei", "state": "leave", "token": "topsecret123"},
        t1,
        cfg,
    )
    assert "See you later" in res_away["message"]
    ctx_bye = asyncio.run(plugin.fetch_context(t1 + timedelta(seconds=10), cfg))
    assert ctx_bye is not None
    assert ctx_bye.preferred_emotion == "see_you_later"
    assert ctx_bye.info_line == "BYE: Sergei"


