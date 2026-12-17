# Solar Flare & Aurora Watch (`solar_flare`)

Monitors keyless NOAA SWPC space weather JSON feeds for geomagnetic storms (Kp index & Stockholm aurora potential) and M/X-class solar flares.

## Data Sources (No API Key Required)
- Planetary Kp index: `https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json`
- Solar flare & space weather alerts: `https://services.swpc.noaa.gov/products/alerts.json`

## Behavior
- Deduplicates flare alerts persistently by alert ID/timestamp in `data/solar_flare_state.json`.
- Triggers `aurora_watch` on geomagnetic storms (`Kp >= kp_threshold`, default `5.0` G1), `tinfoil_hat` on `M`-class flares, and `radiation_alert` on `X`-class flares.
- Contributes ambient `solar_kp` telemetry without taking over the screen during quiet solar weather.
