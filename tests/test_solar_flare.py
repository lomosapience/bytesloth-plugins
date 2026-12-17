"""Unit tests for the `solar_flare` plugin (NOAA SWPC Kp & solar flare feeds)."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "solar_flare"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_solar_flare_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_parse_noaa_kp_and_solar_alerts() -> None:
    mod, _ = _load_plugin()
    now = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)

    kp_rows = [
        ["time_tag", "Kp", "a_running", "station_count"],
        ["2026-12-17 12:00:00.000", "3.00", "15", "8"],
        ["2026-12-17 15:00:00.000", "6.33", "94", "8"],
    ]
    kp = mod.parse_kp_index(kp_rows)
    assert kp is not None
    assert kp["kp"] == 6.33
    assert kp["g_scale"] == "G2"

    alerts = [
        {
            "product_id": "ALTXMF",
            "issue_datetime": "2026-12-17 14:45:00.000",
            "message": "ALERT: X-Ray Flux exceeded M5\nThreshold Reached: 2026 Dec 17 1444 UTC",
        },
        {
            "product_id": "SUMX01",
            "issue_datetime": "2026-12-17 15:10:00.000",
            "message": "SUMMARY: GOES X-ray Flare X1.8 detected on active region 3912.",
        },
        {
            "product_id": "ALTC10",
            "issue_datetime": "2026-12-17 15:15:00.000",
            "message": "Minor C4.1 solar flare.",
        },
    ]
    parsed = mod.parse_solar_alerts(alerts, flare_classes=["M", "X"], now_utc=now)
    codes = {a["flare_code"] for a in parsed}
    assert "M5" in codes
    assert "X1.8" in codes
    assert "C4.1" not in codes


def test_solar_flare_dedup_kp_aurora_and_cooldown(tmp_path: Path, monkeypatch) -> None:
    mod, plugin = _load_plugin()
    state_file = tmp_path / "solar_state.json"
    t0 = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)

    sample_kp = {"kp": 2.3, "g_scale": "G0", "time_tag": "2026-12-17 15:00:00"}
    sample_alerts = [
        {
            "id": "SUMX01:2026-12-17 15:10:00:X1.8",
            "product_id": "SUMX01",
            "issue_datetime": "2026-12-17 15:10:00",
            "flare_class": "X",
            "flare_code": "X1.8",
            "summary": "NOAA X1.8 solar flare alert",
        }
    ]

    async def fake_fetch(flare_classes, now_utc):
        return sample_kp, sample_alerts

    monkeypatch.setattr(plugin, "_fetch_noaa", fake_fetch)

    cfg = {
        "kp_threshold": 5.0,
        "flare_classes": ["M", "X"],
        "poll_interval_sec": 60,
        "cooldown_min": 60,
        "event_display_minutes": 15,
        "state_path": str(state_file),
    }

    # 1. X-class flare triggers radiation_alert immediately
    ctx1 = asyncio.run(plugin.fetch_context(t0, cfg))
    assert ctx1 is not None
    assert ctx1.triggers_costume is True
    assert ctx1.preferred_emotion == "radiation_alert"
    assert ctx1.badge == "X-FLARE"
    assert len(ctx1.info_line) <= 22

    # 2. Same flare ID after display expires (20m) is deduplicated -> quiet ambient only
    plugin._last_poll_at = None
    ctx2 = asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=20), cfg))
    assert ctx2 is not None
    assert ctx2.triggers_costume is False
    assert ctx2.ambient_data["solar_kp"] == 2.3

    # 3. Kp jumps to 5.67 (G1) -> triggers aurora_watch!
    sample_kp = {"kp": 5.67, "g_scale": "G1", "time_tag": "2026-12-17 16:00:00"}
    plugin._last_poll_at = None
    ctx3 = asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=30), cfg))
    assert ctx3 is not None
    assert ctx3.triggers_costume is True
    assert ctx3.preferred_emotion == "aurora_watch"
    assert ctx3.badge == "AURORA G1"
    assert "AURORA" in ctx3.info_line

    # 4. Offline failure after event expires -> returns None cleanly
    async def offline_fetch(flare_classes, now_utc):
        return None, None

    monkeypatch.setattr(plugin, "_fetch_noaa", offline_fetch)
    plugin._last_poll_at = None
    plugin._cached_kp = None
    plugin._cached_alerts = []
    ctx4 = asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=90), cfg))
    assert ctx4 is None
