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

    # Route summary extraction sorts alphanumeric lines naturally (25M, 26M BEFORE 443!) and keeps >10 routes
    hub_departures = {
        "departures": [
            {"destination": f"Dest{i}", "direction_code": 1, "state": "EXPECTED", "line": {"designation": str(420 + i), "transport_mode": "BUS"}}
            for i in range(15)
        ]
        + [
            {"destination": "Saltsjöbaden", "direction_code": 1, "state": "EXPECTED", "line": {"designation": "25M", "transport_mode": "BUS"}},
            {"destination": "Solsidans station", "direction_code": 1, "state": "EXPECTED", "line": {"designation": "26M", "transport_mode": "BUS"}},
        ]
    }
    hub_summary = mod.summarize_site_routes(hub_departures)
    assert len(hub_summary["routes"]) == 17
    assert hub_summary["routes"][0]["line"] == "25M"
    assert hub_summary["routes"][1]["line"] == "26M"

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

    # 1. Onboarding via UI actions: discover nearby stops & click routes directly (zero typing!)
    monkeypatch.setattr(plugin, "_load_or_fetch_sites_sync", lambda s=None: SAMPLE_SITES)
    monkeypatch.setattr(plugin, "_geocode_address_sync", lambda q: (59.3150, 18.1630))
    monkeypatch.setattr(
        plugin,
        "_fetch_site_routes_sync",
        lambda sids, settings=None: {
            int(sid): {
                **mod.summarize_site_routes(SAMPLE_DEPARTURES),
                "routes_loaded": True,
                "routes_schema": mod.ROUTES_SCHEMA_VERSION,
            }
            for sid in sids
        },
    )

    res_search = plugin.handle_action("search_stops", {"query": "Nacka strand"}, thu_morning, settings)
    assert "Found 3 SL stop(s)" in res_search["message"]
    stop_cards = [i for i in res_search["view"]["left_items"] if i["id"].startswith("site_")]
    assert len(stop_cards) == 3
    assert "min walk" in stop_cards[0]["time_label"]
    # Zero text input box on stop cards: clickable mode buttons + per-route clickable sub-rows!
    assert "input" not in stop_cards[0]
    mode_labels = [a["label"] for a in stop_cards[0]["actions"]]
    assert "+ All SHIP" in mode_labels and "+ All BUS" in mode_labels
    sub_titles = [s["title"] for s in stop_cards[0]["sub_items"]]
    assert "SHIP 80 -> Nybroplan" in sub_titles
    assert "SHIP 80 -> Ropsten" in sub_titles
    assert "BUS 443 -> Slussen" in sub_titles

    # Click "+ Add to Window" on SHIP 80 -> Nybroplan AND also BUS 443 -> Slussen from the SAME stop!
    ship_sub = [s for s in stop_cards[0]["sub_items"] if s["title"] == "SHIP 80 -> Nybroplan"][0]
    res_add = plugin.handle_action(
        "add_stop",
        ship_sub["actions"][0]["payload"],
        thu_morning,
        settings,
    )
    assert "Added Nacka strand" in res_add["message"]
    # Clicking a second route on the same stop keeps BOTH routes!
    bus_sub = [s for s in stop_cards[0]["sub_items"] if s["title"] == "BUS 443 -> Slussen"][0]
    res_add2 = plugin.handle_action("add_stop", bus_sub["actions"][0]["payload"], thu_morning, settings)
    assert len(plugin._load_config(settings)["schedule"][0]["stops"]) == 2
    # Remove the BUS route so the remaining assertion checks pure SHIP 80 ferry behavior
    plugin.handle_action("remove_stop", {"window_index": 0, "stop_index": 1}, thu_morning, settings)

    # Verify right-hand panel has ZERO string filter prompts & ZERO pipe-string window inputs!
    view_now = plugin.get_ui_state(thu_morning, settings)
    win0_card = [i for i in view_now["right_items"] if i["id"] == "win_0"][0]
    add_win_card = [i for i in view_now["right_items"] if i["id"] == "add_new_window"][0]
    assert "input" not in add_win_card
    assert all(a["name"] != "edit_stop_filters" for sub in win0_card["sub_items"] for a in sub["actions"])
    assert any(a["name"] == "add_window_preset" for a in add_win_card["actions"])

    # Delete Window button is always available even when only 1 window exists, and deleting all windows persists cleanly
    assert any(a["name"] == "remove_window" and a["label"] == "Delete Window" for a in win0_card["actions"])

    # Test 1-click preset window, 30-min time stepper, and day cycling
    res_ev = plugin.handle_action("add_window_preset", {"preset": "evening"}, thu_morning, settings)
    assert "Evening commute" in res_ev["message"]
    # Test native time picker + individual day pill updates via update_window
    plugin.handle_action(
        "update_window",
        {"window_index": 1, "start_time": "17:15", "end_time": "19:45", "days": ["mon", "wed", "fri"]},
        thu_morning,
        settings,
    )
    cfg_after = plugin._load_config(settings)
    assert cfg_after["schedule"][1]["start_time"] == "17:15"
    assert cfg_after["schedule"][1]["end_time"] == "19:45"
    assert cfg_after["schedule"][1]["days"] == ["mon", "wed", "fri"]
    assert (PLUGIN_DIR / "ui" / "index.html").is_file()
    assert "custom_data" in plugin.get_ui_state(thu_morning, settings)
    plugin.handle_action("remove_window", {"window_index": 1}, thu_morning, settings)

    # Also verify deleting the last remaining window works cleanly without recreating it
    res_empty = plugin.handle_action("remove_window", {"window_index": 0}, thu_morning, settings)
    assert plugin._load_config(settings)["schedule"] == []
    assert len(res_empty["view"]["right_items"]) == 1  # Only the Add Commute Window preset card remains
    # Re-add the SHIP 80 route -> auto-creates a Morning commute window (07:30-09:30) and adds the route!
    plugin.handle_action("add_stop", ship_sub["actions"][0]["payload"], thu_morning, settings)
    assert len(plugin._load_config(settings)["schedule"]) == 1

    # 2. Outside commute window (Saturday) -> completely dormant without calling SL API
    api_called = False

    async def fake_fetch_stop(client, stop_cfg, now, min_walk_time_min, max_results, settings):
        nonlocal api_called
        api_called = True
        return mod.parse_sl_departures(SAMPLE_DEPARTURES, now, stop_cfg, min_walk_time_min, max_results)

    monkeypatch.setattr(plugin, "_fetch_stop_departures", fake_fetch_stop)

    assert asyncio.run(plugin.fetch_context(sat_morning, settings)) is None
    assert api_called is False

    # 3. Inside active Thursday morning window -> fetches departures and renders pirate/captain ferry sprite!
    ctx = asyncio.run(plugin.fetch_context(thu_morning, settings))
    assert api_called is True
    assert ctx is not None
    assert ctx.triggers_costume is True
    assert ctx.badge == "SL FERRY"
    assert ctx.preferred_emotion in {"ferry_pirate", "captain_wheel", "ferry_commute"}
    assert ctx.live_poll_seconds == 60
    assert "12m,42m" in ctx.info_line
    assert len(ctx.info_line) <= 22

    # 3b. BUS departure renders bus_driver sprite!
    plugin.handle_action("remove_stop", {"window_index": 0, "stop_index": 0}, thu_morning, settings)
    plugin.handle_action("add_stop", bus_sub["actions"][0]["payload"], thu_morning, settings)
    ctx_bus = asyncio.run(plugin.fetch_context(datetime(2026, 12, 17, 9, 5), settings))  # 09:17 is 12m away -> bus_driver!
    assert ctx_bus is not None
    assert ctx_bus.badge == "SL BUS"
    assert ctx_bus.preferred_emotion == "bus_driver"
    # Restore SHIP 80 for hurry_catch assertion
    plugin.handle_action("remove_stop", {"window_index": 0, "stop_index": 0}, thu_morning, settings)
    plugin.handle_action("add_stop", ship_sub["actions"][0]["payload"], thu_morning, settings)

    # 4. When next departure is soon (<= min_walk + 4 = 9 min) -> hurry_catch!
    thu_hurry = datetime(2026, 12, 17, 9, 15)  # 09:22 is 7m away (catchable, hurry!)
    ctx_hurry = asyncio.run(plugin.fetch_context(thu_hurry, settings))
    assert ctx_hurry is not None
    assert ctx_hurry.preferred_emotion == "hurry_catch"
