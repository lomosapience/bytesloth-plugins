# Stockholm SL Transit (`stockholm_transit`)

Customizable Stockholm public transit (SL) commuter display for ByteSloth using the keyless **Trafiklab SL Transport v1** API.

## Features
- **Address-First Onboarding:** Enter a home address, neighborhood, or coordinates in the **SL Transit** Admin Dashboard tab (or run `python3 plugins/stockholm_transit/scripts/setup_commute.py`) to discover nearby SL piers, bus stops, and metro/train stations within `walk_radius_m` (default `800m`).
- **Multi-Stop & Mode Filtering:** Track multiple stops per commute window with per-stop `transport_modes` (`SHIP`, `BUS`, `METRO`, `TRAIN`, `TRAM`), optional `lines`, `direction_code`, and `destination_filter`.
- **Personal Commute Schedules:** Configure one or more active time windows (e.g. `Mon-Fri 09:00-10:00` morning ferry + `17:00-18:30` evening return). Outside active windows, the plugin stays quiet with zero SL API calls.
- **Walk-Time Cutoff & Compact E-Ink Layout:** Hides departures sooner than `min_walk_time_min` (default `5 min`) and formats the top `max_results` (default `3`) cleanly for the 250×122 Waveshare V4 screen.
- **Pi Zero 2 W Friendly:** Compacts the SL sites catalog to a lightweight 7-day disk cache, uses async `httpx` with strict 6s timeouts, and falls back gracefully when offline.
