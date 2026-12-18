"""ISS Overhead Tracker plugin — keyless real-time International Space Station flyby alerts.

Features:
- Primary keyless telemetry via `api.wheretheiss.at/v1/satellites/25544` (altitude, velocity,
  sunlit/eclipsed state) with automatic fallback to `api.open-notify.org/iss-now.json`.
- Pure-Python Haversine great-circle distance and solar elevation twilight calculation
  (zero extra network calls, tiny RAM footprint for Raspberry Pi Zero 2 W).
- Atomic JSON cooldown & event persistence (`iss_overhead_state.json`) and graceful
  offline fallback.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

WHERETHEISS_URL = "https://api.wheretheiss.at/v1/satellites/25544"
OPEN_NOTIFY_URL = "http://api.open-notify.org/iss-now.json"
HTTP_TIMEOUT = 6.0
EARTH_RADIUS_KM = 6371.0088
DEFAULT_LAT = 59.3293
DEFAULT_LON = 18.0686
DEFAULT_ALTITUDE_KM = 420.0
DEFAULT_VELOCITY_KMH = 27600.0


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 lat/lon points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def solar_elevation_deg(lat: float, lon: float, dt_utc: datetime) -> float:
    """Approximate local solar elevation angle in degrees (NOAA simplified equation).

    Positive values mean daytime (sun above horizon); `< -0.833` means after sunset /
    before sunrise; `< -6.0` means past civil twilight (dark enough to spot the ISS).
    """
    utc = _to_utc(dt_utc)
    day_of_year = utc.timetuple().tm_yday
    frac_hour = utc.hour + utc.minute / 60.0 + utc.second / 3600.0
    gamma = 2.0 * math.pi / 365.0 * (day_of_year - 1 + (frac_hour - 12.0) / 24.0)

    # Equation of time (minutes)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    # Solar declination (radians)
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )

    true_solar_min = (frac_hour * 60.0 + eqtime + 4.0 * lon) % 1440.0
    hour_angle_deg = true_solar_min / 4.0 - 180.0
    ha_rad = math.radians(hour_angle_deg)
    lat_rad = math.radians(lat)

    sin_elev = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha_rad)
    sin_elev = max(-1.0, min(1.0, sin_elev))
    return math.degrees(math.asin(sin_elev))


def classify_pass_visibility(
    user_lat: float,
    user_lon: float,
    dt_utc: datetime,
    iss_visibility: str = "",
) -> dict[str, Any]:
    """Classify local sky darkness and ISS visibility (`visible_night`, `night`, or `daylight`)."""
    sun_elev = solar_elevation_deg(user_lat, user_lon, dt_utc)
    is_night = sun_elev < -0.833
    iss_vis_norm = str(iss_visibility or "").strip().lower()

    if not is_night:
        mode = "daylight"
        label = "Daytime pass"
        short_tag = "DAY"
    elif iss_vis_norm == "daylight" or (not iss_vis_norm and sun_elev >= -18.0):
        mode = "visible_night"
        label = "Visible night pass (look up!)"
        short_tag = "VIS"
    else:
        mode = "night"
        label = "Night pass (eclipsed)"
        short_tag = "NGT"

    return {
        "mode": mode,
        "is_night": is_night,
        "sun_elevation_deg": round(sun_elev, 1),
        "label": label,
        "short_tag": short_tag,
    }


def parse_iss_payload(data: dict[str, Any], source: str = "wheretheiss") -> dict[str, Any] | None:
    """Parse either wheretheiss.at or open-notify JSON into a normalized ISS telemetry dict."""
    if not isinstance(data, dict):
        return None
    try:
        if "iss_position" in data and isinstance(data["iss_position"], dict):
            pos = data["iss_position"]
            lat = float(pos["latitude"])
            lon = float(pos["longitude"])
            return {
                "latitude": lat,
                "longitude": lon,
                "altitude_km": DEFAULT_ALTITUDE_KM,
                "velocity_kmh": DEFAULT_VELOCITY_KMH,
                "visibility": "",
                "source": "open-notify",
            }
        lat = float(data["latitude"])
        lon = float(data["longitude"])
        alt = float(data.get("altitude", DEFAULT_ALTITUDE_KM))
        vel = float(data.get("velocity", DEFAULT_VELOCITY_KMH))
        vis = str(data.get("visibility") or "").strip().lower()
        return {
            "latitude": lat,
            "longitude": lon,
            "altitude_km": round(alt, 1),
            "velocity_kmh": round(vel, 0),
            "visibility": vis,
            "source": source,
        }
    except (KeyError, TypeError, ValueError):
        return None


async def fetch_iss_position(client: httpx.AsyncClient) -> dict[str, Any] | None:
    """Fetch current ISS coordinates from wheretheiss.at with open-notify fallback."""
    for url, src in ((WHERETHEISS_URL, "wheretheiss"), (OPEN_NOTIFY_URL, "open-notify")):
        try:
            resp = await client.get(url, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            parsed = parse_iss_payload(resp.json(), source=src)
            if parsed is not None:
                return parsed
        except Exception as exc:
            logger.debug("ISS fetch via %s failed: %s", src, exc)
    return None


class Plugin(BasePlugin):
    """International Space Station overhead tracker for ByteSloth."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._last_poll_at: datetime | None = None
        self._cached_telemetry: dict[str, Any] | None = None

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "iss_overhead_state.json"
        return self.plugin_dir.parent.parent / "data" / "iss_overhead_state.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 1,
            "last_alert_at": None,
            "active_event": None,
            "pass_count": 0,
            "last_position": None,
        }
        if not path.exists():
            return default_state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default_state)
                merged.update(raw)
                return merged
        except Exception as exc:
            logger.warning("Failed to read iss_overhead state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    @staticmethod
    def _resolve_coords(settings: dict[str, Any]) -> tuple[float, float]:
        def _as_float(val: Any, env_keys: tuple[str, ...], fallback: float) -> float:
            if val is not None and str(val).strip() != "":
                try:
                    return float(val)
                except (TypeError, ValueError):
                    pass
            for k in env_keys:
                env_val = os.environ.get(k)
                if env_val:
                    try:
                        return float(env_val)
                    except ValueError:
                        pass
            return fallback

        lat = _as_float(settings.get("latitude"), ("BYTESLOTH_LATITUDE", "DEFAULT_LAT", "LATITUDE"), DEFAULT_LAT)
        lon = _as_float(settings.get("longitude"), ("BYTESLOTH_LONGITUDE", "DEFAULT_LON", "LONGITUDE"), DEFAULT_LON)
        return lat, lon

    def _build_event_context(
        self,
        event: dict[str, Any],
        now_utc: datetime,
        poll_interval_sec: int,
        ambient: dict[str, Any],
    ) -> PluginContext | None:
        if not event:
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        dist_km = int(round(float(event.get("distance_km", 0))))
        alt_km = int(round(float(event.get("altitude_km", DEFAULT_ALTITUDE_KM))))
        vel_kmh = int(round(float(event.get("velocity_kmh", DEFAULT_VELOCITY_KMH))))
        vis_mode = str(event.get("visibility_mode") or "daylight")
        vis_label = str(event.get("visibility_label") or "Daytime pass")
        short_tag = str(event.get("short_tag") or "DAY")
        sig = str(event.get("event_signature") or "")

        if vis_mode == "visible_night":
            badge = "ISS NIGHT"
            emotion = "iss_flyby"
            fallbacks = [
                f"Look up! ISS {dist_km}km away at {alt_km}km altitude!",
                f"ISS visible overhead! {dist_km}km out, {vel_kmh} km/h.",
                f"Wave at the astronauts! ISS flying {dist_km}km away.",
            ]
        elif vis_mode == "night":
            badge = "ISS PASS"
            emotion = "stargazing"
            fallbacks = [
                f"ISS gliding overhead in shadow: {dist_km}km away.",
                f"Space station pass! {dist_km}km away, {alt_km}km high.",
                f"ISS overhead tonight ({dist_km}km) at {vel_kmh} km/h.",
            ]
        else:
            badge = "ISS PASS"
            emotion = "day_pass"
            fallbacks = [
                f"ISS daytime flyby! {dist_km}km away, {alt_km}km up.",
                f"Space station overhead right now ({dist_km}km away)!",
                f"ISS zooming past at {vel_kmh} km/h ({dist_km}km out).",
            ]

        info_line = sanitize_caption(f"ISS {dist_km}km {alt_km}km {short_tag}", max_length=22)
        return PluginContext(
            badge=badge,
            summary=(
                f"International Space Station passing {dist_km} km from home "
                f"(altitude {alt_km} km, speed {vel_kmh} km/h, {vis_label})."
            ),
            details=(
                f"ISS real-time telemetry: distance={dist_km} km, altitude={alt_km} km, "
                f"velocity={vel_kmh} km/h, visibility={vis_label}. "
                f"Share a fun space-nerd reaction in <= 70 plain ASCII chars."
            ),
            preferred_emotion=emotion,
            info_line=info_line,
            event_signature=sig,
            live_poll_seconds=max(30, min(180, poll_interval_sec)),
            ambient_data=ambient,
            fallback_captions=fallbacks,
            stat_deltas={"curiosity": 3, "morale": 6, "stress": -5},
        )

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        user_lat, user_lon = self._resolve_coords(settings)
        radius_km = max(50.0, float(settings.get("radius_km", 500)))
        only_visible_night = bool(settings.get("only_visible_night", False))
        poll_interval_sec = max(30, int(settings.get("poll_interval_sec", 120)))
        cooldown_min = max(5.0, float(settings.get("cooldown_min", 45)))
        display_min = max(2.0, float(settings.get("event_display_minutes", 8)))

        state = self._load_state(settings)

        # In-memory rate guard respecting poll_interval_sec
        telemetry = self._cached_telemetry
        should_poll = (
            self._last_poll_at is None
            or (now_utc - self._last_poll_at).total_seconds() >= poll_interval_sec
        )
        if should_poll:
            async with httpx.AsyncClient(
                headers={"User-Agent": "ByteSloth-ISS/1.0"},
                follow_redirects=True,
            ) as client:
                fresh = await fetch_iss_position(client)
            if fresh is not None:
                telemetry = fresh
                self._cached_telemetry = fresh
                self._last_poll_at = now_utc

        if telemetry is None:
            # Offline graceful fallback: keep showing an already active unexpired pass, else dormant
            return self._build_event_context(
                state.get("active_event") or {},
                now_utc,
                poll_interval_sec,
                ambient={},
            )

        dist_km = round(
            haversine_km(user_lat, user_lon, telemetry["latitude"], telemetry["longitude"]),
            1,
        )
        vis = classify_pass_visibility(
            user_lat,
            user_lon,
            now_utc,
            iss_visibility=telemetry.get("visibility", ""),
        )
        ambient = {
            "iss_distance_km": dist_km,
            "iss_altitude_km": telemetry["altitude_km"],
            "iss_velocity_kmh": telemetry["velocity_kmh"],
            "iss_visibility": vis["mode"],
        }

        state["last_position"] = {
            "lat": telemetry["latitude"],
            "lon": telemetry["longitude"],
            "distance_km": dist_km,
            "updated_at": now_utc.isoformat(),
        }
        state_dirty = False

        # If inside radius, either update active pass telemetry or fire a new pass alert
        in_range = dist_km <= radius_km
        visibility_ok = (not only_visible_night) or vis["is_night"]

        active_ev = state.get("active_event")
        active_expires = _parse_iso(active_ev.get("expires_at")) if isinstance(active_ev, dict) else None
        event_is_live = active_expires is not None and now_utc < active_expires

        if in_range and visibility_ok:
            if event_is_live and isinstance(active_ev, dict):
                # Refresh live distance while pass is still unfolding
                active_ev["distance_km"] = dist_km
                active_ev["altitude_km"] = telemetry["altitude_km"]
                active_ev["velocity_kmh"] = telemetry["velocity_kmh"]
                state_dirty = True
            else:
                last_alert_dt = _parse_iso(state.get("last_alert_at"))
                cooldown_ok = (
                    last_alert_dt is None
                    or (now_utc - last_alert_dt).total_seconds() >= cooldown_min * 60.0
                )
                if cooldown_ok:
                    state["last_alert_at"] = now_utc.isoformat()
                    state["pass_count"] = int(state.get("pass_count", 0)) + 1
                    state["active_event"] = {
                        "distance_km": dist_km,
                        "altitude_km": telemetry["altitude_km"],
                        "velocity_kmh": telemetry["velocity_kmh"],
                        "visibility_mode": vis["mode"],
                        "visibility_label": vis["label"],
                        "short_tag": vis["short_tag"],
                        "created_at": now_utc.isoformat(),
                        "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                        "event_signature": f"iss:pass:{now_utc.strftime('%Y%m%d%H%M')}",
                    }
                    state_dirty = True

        if state_dirty:
            self._save_state(state, settings)

        ev_ctx = self._build_event_context(
            state.get("active_event") or {},
            now_utc,
            poll_interval_sec,
            ambient,
        )
        if ev_ctx is not None:
            return ev_ctx

        # Ambient background awareness when ISS is far away
        return PluginContext(
            badge="ISS",
            summary=f"ISS is currently {int(round(dist_km))} km away at {int(round(telemetry['altitude_km']))} km altitude.",
            details="",
            preferred_emotion="stargazing",
            triggers_costume=False,
            ambient_data=ambient,
            fallback_captions=[f"ISS orbiting {int(round(dist_km))} km away."],
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="iss_visible_night",
                label="ISS: Visible Night Pass",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="ISS NIGHT",
                    summary="International Space Station passing 165 km from home (altitude 421 km, speed 27580 km/h, Visible night pass).",
                    details="ISS is sunlit against a dark sky right above Stockholm!",
                    preferred_emotion="iss_flyby",
                    info_line="ISS 165km 421km VIS",
                    fallback_captions=["Look up! ISS 165km away at 421km altitude!"],
                ),
            ),
            Scenario(
                id="iss_day_pass",
                label="ISS: Daytime Flyby",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="ISS PASS",
                    summary="International Space Station passing 240 km from home (altitude 419 km, speed 27600 km/h, Daytime pass).",
                    details="ISS is zipping overhead during daytime.",
                    preferred_emotion="day_pass",
                    info_line="ISS 240km 419km DAY",
                    fallback_captions=["ISS daytime flyby! 240km away, 419km up."],
                ),
            ),
            Scenario(
                id="iss_stargazing",
                label="ISS: Stargazing",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="ISS PASS",
                    summary="International Space Station gliding overhead in Earth's shadow (310 km away).",
                    details="Night pass while ISS is eclipsed.",
                    preferred_emotion="stargazing",
                    info_line="ISS 310km 420km NGT",
                    fallback_captions=["ISS gliding overhead in shadow: 310km away."],
                ),
            ),
        ]
