#!/usr/bin/env python3
"""Interactive address-first CLI setup wizard for ByteSloth `stockholm_transit`.

Usage:
    python3 plugins/stockholm_transit/scripts/setup_commute.py [--config data/stockholm_transit_config.json]

Walks through:
1. Home address, neighborhood, or `lat, lon` -> resolves nearby SL stops within `walk_radius_m`.
2. Choosing one or more departure stops (`site_id` + human-readable name).
3. Selecting preferred transport modes per stop (`SHIP`, `BUS`, `METRO`, `TRAIN`, `TRAM`).
4. Optional line numbers, direction code, and destination keyword filters.
5. Configuring personal commute schedule window (name, days, start_time, end_time).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = SCRIPT_DIR.parent


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("sl_transit_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ByteSloth Stockholm SL Transit commute setup wizard.")
    parser.add_argument(
        "--config",
        default="",
        help="Path to stockholm_transit_config.json (default: ./data/stockholm_transit_config.json).",
    )
    parser.add_argument("--radius", type=int, default=800, help="Walk radius in meters (default: 800).")
    args = parser.parse_args(argv)

    # Ensure ByteSloth core imports resolve when run from repo root
    repo_root = PLUGIN_DIR.parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    mod = _load_provider_module()
    from app.core.plugin_base import PluginManifest
    import yaml

    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    plugin = mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)
    settings = {"walk_radius_m": args.radius}
    if args.config:
        settings["config_path"] = args.config

    print("=== ByteSloth Stockholm SL Transit Setup ===")
    query = input("1. Enter your home address, area, or lat,lon (e.g. Nacka strand): ").strip()
    if not query:
        print("Aborted: no address/area provided.")
        return 1

    print(f"Searching SL stops within {args.radius}m of '{query}'...")
    found = plugin.discover_nearby_stops(query, settings=settings)
    results = found["results"]
    if not results:
        print("No SL stops matched. Try a broader neighborhood name or exact lat,lon.")
        return 1

    print("\nNearby SL stops:")
    for idx, r in enumerate(results, start=1):
        walk_m = r.get("walk_minutes")
        dist = f"~{walk_m} min walk ({r['distance_m']}m)" if walk_m is not None else "name match"
        routes = f" | Routes: {r['routes_text']}" if r.get("routes_text") else ""
        print(f"  [{idx}] {r['site_name']} (site_id={r['site_id']}, {dist}){routes}")

    picks_raw = input("\n2. Pick one or more stop numbers (comma-separated, e.g. 1,2): ").strip()
    selected_stops = []
    for tok in picks_raw.split(","):
        tok = tok.strip()
        if not tok.isdigit():
            continue
        i = int(tok) - 1
        if not (0 <= i < len(results)):
            continue
        st = results[i]
        print(f"\nConfiguring stop: {st['site_name']} (ID {st['site_id']})")
        modes_raw = input("   Transport modes [SHIP,BUS,METRO,TRAIN,TRAM] (blank=ALL): ").strip()
        modes = [
            m.strip().upper()
            for m in modes_raw.split(",")
            if m.strip().upper() in mod.VALID_MODES
        ]
        lines_raw = input("   Optional line numbers (comma-separated, e.g. 80; blank=ALL): ").strip()
        lines = [x.strip() for x in lines_raw.split(",") if x.strip()]
        dir_raw = input("   Optional direction_code (1 or 2; blank=ALL): ").strip()
        dir_code = int(dir_raw) if dir_raw.isdigit() else None
        dest_raw = input("   Optional destination keywords (comma-separated, e.g. Nybroplan; blank=ALL): ").strip()
        dests = [x.strip() for x in dest_raw.split(",") if x.strip()]
        selected_stops.append(
            {
                "site_id": st["site_id"],
                "site_name": st["site_name"],
                "transport_modes": modes,
                "lines": lines,
                "direction_code": dir_code,
                "destination_filter": dests,
            }
        )

    if not selected_stops:
        print("No valid stops selected.")
        return 1

    print("\n3. Configure commute schedule window:")
    wname = input("   Window name [Morning office commute]: ").strip() or "Morning office commute"
    days_raw = input("   Days [mon,tue,wed,thu,fri]: ").strip() or "mon,tue,wed,thu,fri"
    days = [d.strip().lower()[:3] for d in days_raw.split(",") if d.strip().lower()[:3] in mod.DAY_NAMES]
    start_t = input("   Start time HH:MM [09:00]: ").strip() or "09:00"
    end_t = input("   End time HH:MM [10:00]: ").strip() or "10:00"

    cfg = plugin._load_config(settings)
    cfg["schedule"] = [
        {
            "name": wname,
            "days": days or ["mon", "tue", "wed", "thu", "fri"],
            "start_time": start_t,
            "end_time": end_t,
            "stops": selected_stops,
        }
    ]
    cfg["selected_window_index"] = 0
    plugin._save_config(cfg, settings)

    print(f"\nSaved SL commute config to: {plugin._config_file(settings)}")
    print(json.dumps(cfg["schedule"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
