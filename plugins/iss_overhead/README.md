# ISS Overhead Tracker (`iss_overhead`)

Tracks the International Space Station (ISS) in real time and wakes ByteSloth with space-nerd excitement whenever the station flies near your home location.

## Features
- **Zero API keys required:** Uses `https://api.wheretheiss.at/v1/satellites/25544` with automatic fallback to `http://api.open-notify.org/iss-now.json`.
- **Local day/night visibility check:** Pure-Python solar elevation math distinguishes sunlit visible night passes (`VIS`), shadowed night passes (`NGT`), and daytime flybys (`DAY`) with zero extra HTTP calls.
- **Pi Zero 2 W friendly:** Non-blocking async `httpx` with strict 6s timeout, in-memory poll throttling, persistent cooldown (`iss_overhead_state.json`), and graceful offline fallback.
