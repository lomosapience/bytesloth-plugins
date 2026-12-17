"""Unit tests for the `iss_overhead` plugin."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "iss_overhead"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_iss_overhead_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_haversine_and_solar_visibility() -> None:
    mod, _ = _load_plugin()
    # Stockholm to itself = 0 km; Stockholm to Uppsala (~63 km)
    assert mod.haversine_km(59.3293, 18.0686, 59.3293, 18.0686) == 0.0
    dist = mod.haversine_km(59.3293, 18.0686, 59.8586, 17.6389)
    assert 55.0 <= dist <= 70.0

    # Stockholm midday in June -> daylight; midnight in December -> night
    june_noon = datetime(2026, 6, 21, 10, 30, tzinfo=timezone.utc)
    dec_night = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)
    day_vis = mod.classify_pass_visibility(59.3293, 18.0686, june_noon, iss_visibility="daylight")
    night_vis = mod.classify_pass_visibility(59.3293, 18.0686, dec_night, iss_visibility="daylight")
    eclipsed_vis = mod.classify_pass_visibility(59.3293, 18.0686, dec_night, iss_visibility="eclipsed")

    assert day_vis["mode"] == "daylight"
    assert day_vis["is_night"] is False
    assert night_vis["mode"] == "visible_night"
    assert night_vis["is_night"] is True
    assert eclipsed_vis["mode"] == "night"


def test_iss_pass_alert_cooldown_night_filter_and_offline(tmp_path: Path, monkeypatch) -> None:
    mod, plugin = _load_plugin()
    state_file = tmp_path / "iss_state.json"
    dec_night = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)
    june_noon = datetime(2026, 6, 21, 10, 30, tzinfo=timezone.utc)

    current_payload = {
        "latitude": 59.5,
        "longitude": 18.2,
        "altitude_km": 420.5,
        "velocity_kmh": 27600.0,
        "visibility": "daylight",
        "source": "wheretheiss",
    }

    async def fake_fetch(_client):
        return current_payload

    monkeypatch.setattr(mod, "fetch_iss_position", fake_fetch)

    cfg = {
        "latitude": 59.3293,
        "longitude": 18.0686,
        "radius_km": 500,
        "only_visible_night": True,
        "poll_interval_sec": 60,
        "cooldown_min": 45,
        "event_display_minutes": 8,
        "state_path": str(state_file),
    }

    # 1. Daytime pass suppressed when only_visible_night=True -> ambient only
    ctx_day = asyncio.run(plugin.fetch_context(june_noon, cfg))
    assert ctx_day is not None
    assert ctx_day.triggers_costume is False
    assert ctx_day.ambient_data["iss_visibility"] == "daylight"

    # 2. Night visible pass triggers high-priority iss_flyby alert
    plugin._last_poll_at = None
    ctx_night = asyncio.run(plugin.fetch_context(dec_night, cfg))
    assert ctx_night is not None
    assert ctx_night.triggers_costume is True
    assert ctx_night.preferred_emotion == "iss_flyby"
    assert ctx_night.badge == "ISS NIGHT"
    assert "VIS" in ctx_night.info_line
    assert len(ctx_night.info_line) <= 22

    # 3. After display window (10m) but within cooldown (45m) -> ambient only (no spam)
    plugin._last_poll_at = None
    ctx_cool = asyncio.run(plugin.fetch_context(dec_night + timedelta(minutes=12), cfg))
    assert ctx_cool is not None
    assert ctx_cool.triggers_costume is False

    # 4. Offline failure with no active event -> returns None gracefully
    async def fail_fetch(_client):
        return None

    monkeypatch.setattr(mod, "fetch_iss_position", fail_fetch)
    plugin._last_poll_at = None
    plugin._cached_telemetry = None
    ctx_offline = asyncio.run(plugin.fetch_context(dec_night + timedelta(minutes=60), cfg))
    assert ctx_offline is None
