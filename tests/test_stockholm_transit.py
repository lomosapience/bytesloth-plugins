"""Unit tests for the `stockholm_transit` plugin (SL discovery, filtering, schedule, UI actions)."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "stockholm_transit"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_stockholm_transit_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


SAMPLE_SITES = [
    {"id": 4031, "name": "Nacka strand", "lat": 59.3156, "lon": 18.1636},
    {"id": 4032, "name": "Nacka strand (sjövägen)", "lat": 59.3168, "lon": 18.1642},
    {"id": 4010, "name": "Cylindervägen", "lat": 59.3125, "lon": 18.1610},
    {"id": 9999, "name": "Nacka strand Far Away Outlier", "lat": 59.3450, "lon": 18.1636},
    {"id": 9192, "name": "Slussen", "lat": 59.3195, "lon": 18.0721},
]

SAMPLE_DEPARTURES = {
    "departures": [
        {
            "destination": "Nybroplan",
            "direction_code": 1,
            "state": "EXPECTED",
            "display": "3 min",
            "expected": "2026-12-17T09:13:00",
            "line": {"id": 80, "designation": "80", "transport_mode": "SHIP"},
        },
        {
            "destination": "Nybroplan",
            "direction_code": 1,
            "state": "EXPECTED",
            "display": "12 min",
            "expected": "2026-12-17T09:22:00",
            "line": {"id": 80, "designation": "80", "transport_mode": "SHIP"},
        },
        {
            "destination": "Nybroplan",
            "direction_code": 1,
            "state": "EXPECTED",
            "display": "42 min",
            "expected": "2026-12-17T09:52:00",
            "line": {"id": 80, "designation": "80", "transport_mode": "SHIP"},
        },
        {
            "destination": "Ropsten",
            "direction_code": 2,
            "state": "EXPECTED",
            "display": "8 min",
            "expected": "2026-12-17T09:18:00",
            "line": {"id": 80, "designation": "80", "transport_mode": "SHIP"},
        },
        {
            "destination": "Slussen",
            "direction_code": 1,
            "state": "EXPECTED",
            "display": "7 min",
            "expected": "2026-12-17T09:17:00",
            "line": {"id": 443, "designation": "443", "transport_mode": "BUS"},
        },
        {
            "destination": "Nybroplan",
            "direction_code": 1,
            "state": "CANCELLED",
            "display": "15 min",
            "expected": "2026-12-17T09:25:00",
            "line": {"id": 80, "designation": "80", "transport_mode": "SHIP"},
        },
    ]
}


def test_address_nearby_stop_discovery_and_filtering() -> None:
    mod, _ = _load_plugin()

    # Coords near Nacka strand with 800m walk radius finds nearby stops AND strictly excludes 3km+ name outlier (9999)!
    found = mod.find_nearby_sites(
        SAMPLE_SITES,
        query="Nacka strand",
        coords=(59.3150, 18.1630),
        walk_radius_m=800,
    )
    ids = [r["site_id"] for r in found]
    assert 4031 in ids
    assert 4032 in ids
    assert 4010 in ids
    assert 9999 not in ids  # Far-away name match must NOT sneak past walk_radius_m!
    assert 9192 not in ids
    assert found[0]["distance_m"] < 200
    assert found[0]["walk_minutes"] >= 1

    # Route summary extraction groups modes, line numbers, and destinations cleanly
    summary = mod.summarize_site_routes(SAMPLE_DEPARTURES)
    assert summary["modes"] == ["SHIP", "BUS"]
    assert "SHIP 80 (Nybroplan, Ropsten)" in summary["routes_text"]
    assert "BUS 443 (Slussen)" in summary["routes_text"]

    # Parse departures at 09:10 with min_walk_time_min=5, SHIP only, line 80, dest Nybroplan
    now = datetime(2026, 12, 17, 9, 10, tzinfo=timezone.utc)
    stop_cfg = {
        "site_id": 4032,
        "site_name": "Nacka strand",
        "transport_modes": ["SHIP"],
        "lines": ["80"],
        "direction_code": 1,
        "destination_filter": ["Nybroplan"],
    }
    deps = mod.parse_sl_departures(SAMPLE_DEPARTURES, now=now, stop_cfg=stop_cfg, min_walk_time_min=5, max_results=3)
    # 3 min ferry hidden (< min_walk 5m), CANCELLED hidden, Ropsten (dir 2) hidden, BUS 443 hidden
    assert [d["minutes"] for d in deps] == [12, 42]
    assert all(d["mode"] == "SHIP" and d["line"] == "80" for d in deps)

    info = mod.format_departures_info_line(deps)
    assert "80" in info and "12m,42m" in info
    assert len(info) <= 22


def test_schedule_windows_ui_actions_and_live_fetch(tmp_path: Path, monkeypatch) -> None:
    mod, plugin = _load_plugin()
    cfg_file = tmp_path / "transit_cfg.json"
    sites_file = tmp_path / "sites_cache.json"
    settings = {
        "config_path": str(cfg_file),
        "sites_cache_path": str(sites_file),
        "walk_radius_m": 800,
        "min_walk_time_min": 5,
        "max_results": 3,
        "poll_interval_active_sec": 60,
    }

    # Thursday 09:10 (inside default Mon-Fri 09:00-10:00 window)
    thu_morning = datetime(2026, 12, 17, 9, 10)
    # Saturday 09:10 (outside weekday schedule -> dormant, zero API calls!)
    sat_morning = datetime(2026, 12, 19, 9, 10)

    # 1. Onboarding via UI actions: discover nearby stops & add Nacka strand ferry 80
    monkeypatch.setattr(plugin, "_load_or_fetch_sites_sync", lambda s=None: SAMPLE_SITES)
    monkeypatch.setattr(plugin, "_geocode_address_sync", lambda q: (59.3150, 18.1630))
    monkeypatch.setattr(
        plugin,
        "_fetch_site_routes_sync",
        lambda sids, settings=None: {
            int(sid): mod.summarize_site_routes(SAMPLE_DEPARTURES) for sid in sids
        },
    )

    res_search = plugin.handle_action("search_stops", {"query": "Nacka strand"}, thu_morning, settings)
    assert "Found 3 SL stop(s)" in res_search["message"]
    stop_cards = [i for i in res_search["view"]["left_items"] if i["id"].startswith("site_")]
    assert len(stop_cards) == 3
    assert "min walk" in stop_cards[0]["time_label"]
    assert "Routes: SHIP 80" in stop_cards[0]["meta"]
    assert stop_cards[0]["input"]["value"] == "SHIP,BUS"

    res_add = plugin.handle_action(
        "add_stop",
        {"window_index": 0, "site_id": 4032, "site_name": "Nacka strand", "transport_modes": "SHIP"},
        thu_morning,
        settings,
    )
    assert "Added Nacka strand" in res_add["message"]

    plugin.handle_action(
        "edit_stop_filters",
        {"window_index": 0, "stop_index": 0, "filter_spec": "lines=80; dest=Nybroplan; dir=1"},
        thu_morning,
        settings,
    )

    # 2. Outside commute window (Saturday) -> completely dormant without calling SL API
    api_called = False

    async def fake_fetch_stop(client, stop_cfg, now, min_walk_time_min, max_results, settings):
        nonlocal api_called
        api_called = True
        return mod.parse_sl_departures(SAMPLE_DEPARTURES, now, stop_cfg, min_walk_time_min, max_results)

    monkeypatch.setattr(plugin, "_fetch_stop_departures", fake_fetch_stop)

    assert asyncio.run(plugin.fetch_context(sat_morning, settings)) is None
    assert api_called is False

    # 3. Inside active Thursday morning window -> fetches departures and renders ferry_commute!
    ctx = asyncio.run(plugin.fetch_context(thu_morning, settings))
    assert api_called is True
    assert ctx is not None
    assert ctx.triggers_costume is True
    assert ctx.badge == "SL FERRY"
    assert ctx.preferred_emotion == "ferry_commute"
    assert ctx.live_poll_seconds == 60
    assert "12m,42m" in ctx.info_line
    assert len(ctx.info_line) <= 22

    # 4. When next departure is soon (<= min_walk + 4 = 9 min) -> hurry_catch!
    thu_hurry = datetime(2026, 12, 17, 9, 15)  # 09:22 is 7m away (catchable, hurry!)
    ctx_hurry = asyncio.run(plugin.fetch_context(thu_hurry, settings))
    assert ctx_hurry is not None
    assert ctx_hurry.preferred_emotion == "hurry_catch"
