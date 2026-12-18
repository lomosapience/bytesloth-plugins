"""Stockholm SL Transit plugin — customizable schedule-driven SL commuter departures.

Data source:
- Keyless Trafiklab SL Transport v1 API:
  - `https://transport.integration.sl.se/v1/sites` (cached compactly for 7 days on disk)
  - `https://transport.integration.sl.se/v1/sites/{site_id}/departures`
- Optional Nominatim geocoding during address-first stop discovery (with direct
  `lat,lon` and SL stop-name substring fallback so discovery works even offline/cached).

Features:
- Multi-window personal commute schedule (days, start_time, end_time, per-window stops).
- Multi-stop support per window with per-stop `transport_modes` (SHIP, BUS, METRO, TRAIN,
  TRAM), `lines`, `direction_code`, and `destination_filter`.
- Minimum walk-time cutoff (`min_walk_time_min`) so uncatchable departures stay hidden.
- Zero SL API calls outside active commute windows; compact 250x122 e-ink formatting.
- Interactive Web Admin Dashboard tab (`SL Transit`) via ByteSloth's generic `ui_panel`
  plus a matching CLI onboarding helper (`scripts/setup_commute.py`).
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

SL_SITES_URL = "https://transport.integration.sl.se/v1/sites"
SL_DEPARTURES_URL = "https://transport.integration.sl.se/v1/sites/{site_id}/departures"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
HTTP_TIMEOUT = 6.0
SITES_CACHE_TTL_DAYS = 7
EARTH_RADIUS_M = 6371008.8

VALID_MODES = ("SHIP", "BUS", "METRO", "TRAIN", "TRAM")
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
COORDS_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)\s*$")
TIME_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

MODE_BADGE_MAP = {
    "SHIP": "SL FERRY",
    "METRO": "SL METRO",
    "BUS": "SL BUS",
    "TRAIN": "SL RAIL",
    "TRAM": "SL TRAM",
}

DEFAULT_SCHEDULE = [
    {
        "name": "Morning office commute",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "start_time": "09:00",
        "end_time": "10:00",
        "stops": [],
    }
]

DAY_PRESETS: list[tuple[str, list[str]]] = [
    ("Mon-Fri", ["mon", "tue", "wed", "thu", "fri"]),
    ("Daily", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]),
    ("Sat-Sun", ["sat", "sun"]),
]

WINDOW_PRESETS: dict[str, dict[str, Any]] = {
    "morning": {
        "name": "Morning commute",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "start_time": "07:30",
        "end_time": "09:30",
    },
    "late_morning": {
        "name": "Late morning commute",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "start_time": "09:00",
        "end_time": "10:30",
    },
    "evening": {
        "name": "Evening commute",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "start_time": "16:30",
        "end_time": "18:30",
    },
    "weekend": {
        "name": "Weekend outing",
        "days": ["sat", "sun"],
        "start_time": "10:00",
        "end_time": "13:00",
    },
}


def _minutes_to_hhmm(total_minutes: int) -> str:
    clamped = max(0, min(23 * 60 + 45, int(total_minutes)))
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


def _shift_hhmm(hhmm: str, delta_minutes: int) -> str:
    base = _hhmm_to_minutes(hhmm)
    if base is None:
        base = 9 * 60
    return _minutes_to_hhmm(base + delta_minutes)


def _day_preset_label(days: list[str]) -> str:
    norm = [str(d).strip().lower()[:3] for d in (days or []) if str(d).strip()]
    for label, preset_days in DAY_PRESETS:
        if norm == preset_days:
            return label
    if not norm:
        return "Daily"
    return ", ".join(d.title() for d in norm)


def _normalize_swedish(text: str) -> str:
    """Fold Swedish diacritics to plain ASCII for search matching and e-ink rendering."""
    table = str.maketrans(
        {
            "å": "a", "ä": "a", "ö": "o", "é": "e", "ü": "u",
            "Å": "A", "Ä": "A", "Ö": "O", "É": "E", "Ü": "U",
        }
    )
    return str(text or "").translate(table)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_coords_string(raw: str) -> tuple[float, float] | None:
    """Parse `'59.314, 18.163'` into `(lat, lon)` if valid Stockholm/Earth coordinates."""
    m = COORDS_RE.match(str(raw or ""))
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
        return (lat, lon)
    return None


def compact_sites_payload(raw_sites: Any) -> list[dict[str, Any]]:
    """Trim SL `/v1/sites` JSON down to compact `{id, name, lat, lon}` entries for Pi RAM."""
    if not isinstance(raw_sites, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in raw_sites:
        if not isinstance(item, dict):
            continue
        try:
            sid = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if sid in seen:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        lat_raw = item.get("lat")
        lon_raw = item.get("lon")
        lat = float(lat_raw) if lat_raw is not None else None
        lon = float(lon_raw) if lon_raw is not None else None
        seen.add(sid)
        out.append({"id": sid, "name": name, "lat": lat, "lon": lon})
    return out


def estimate_walk_minutes(distance_m: float | int) -> int:
    """Convert straight-line meters to realistic urban walking minutes (~65 m/min effective pace)."""
    return max(1, int(round(float(distance_m) / 65.0)))


ROUTES_SCHEMA_VERSION = 2


def _line_sort_key(line: str) -> tuple[int, str]:
    """Sort SL line numbers naturally: '25M' -> (25, 'M'), '428X' -> (428, 'X')."""
    m = re.match(r"^(\d+)(.*)$", str(line or "").strip())
    if m:
        return (int(m.group(1)), m.group(2).upper())
    return (99999, str(line or "").upper())


def summarize_site_routes(raw_json: Any, max_routes: int = 30) -> dict[str, Any]:
    """Extract unique transport modes and directional routes `(mode, line, dir -> dest)` at an SL stop."""
    if not isinstance(raw_json, dict) or not isinstance(raw_json.get("departures"), list):
        return {"modes": [], "routes": [], "routes_text": ""}

    # Group by (mode, line, direction_code) so each direction is its own 1-click route option
    grouped: dict[tuple[str, str, int | None], list[str]] = {}
    modes_seen: set[str] = set()

    for dep in raw_json["departures"]:
        if not isinstance(dep, dict):
            continue
        if str(dep.get("state") or "").strip().upper() == "CANCELLED":
            continue
        line_obj = dep.get("line") if isinstance(dep.get("line"), dict) else {}
        mode = str(line_obj.get("transport_mode") or "").strip().upper()
        designation = str(line_obj.get("designation") or line_obj.get("id") or "").strip()
        if not mode or not designation:
            continue
        modes_seen.add(mode)
        raw_dir = dep.get("direction_code")
        try:
            dir_code: int | None = int(raw_dir) if raw_dir is not None else None
        except (TypeError, ValueError):
            dir_code = None
        dest = _normalize_swedish(str(dep.get("destination") or dep.get("direction") or "").strip())
        dests = grouped.setdefault((mode, designation, dir_code), [])
        if dest and dest not in dests:
            dests.append(dest)

    mode_order = {m: idx for idx, m in enumerate(VALID_MODES)}
    sorted_keys = sorted(
        grouped.keys(),
        key=lambda k: (
            mode_order.get(k[0], 99),
            _line_sort_key(k[1]),
            k[2] if k[2] is not None else 99,
        ),
    )

    routes: list[dict[str, Any]] = []
    # Also build compact summary grouped by (mode, line) for CLI/text display
    by_line: dict[tuple[str, str], list[str]] = {}
    for mode, line, dir_code in sorted_keys:
        dests = grouped[(mode, line, dir_code)]
        primary_dest = dests[0] if dests else ""
        if len(routes) < max_routes:
            routes.append(
                {
                    "mode": mode,
                    "line": line,
                    "direction_code": dir_code,
                    "destination": primary_dest,
                    "destinations": dests[:2],
                }
            )
        line_dests = by_line.setdefault((mode, line), [])
        for d in dests:
            if d not in line_dests:
                line_dests.append(d)

    chunks: list[str] = []
    for idx, ((mode, line), dests) in enumerate(by_line.items()):
        if idx < 5:
            dest_part = f" ({', '.join(dests[:2])})" if dests else ""
            chunks.append(f"{mode} {line}{dest_part}")
    if len(by_line) > 5:
        chunks.append(f"+{len(by_line) - 5} more")

    sorted_modes = sorted(modes_seen, key=lambda m: mode_order.get(m, 99))
    return {
        "modes": sorted_modes,
        "routes": routes,
        "routes_text": " · ".join(chunks),
    }


def find_nearby_sites(
    sites: list[dict[str, Any]],
    query: str = "",
    coords: tuple[float, float] | None = None,
    walk_radius_m: float = 800.0,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Find SL stops strictly within `walk_radius_m` of `coords`, falling back to name search."""
    q_norm = _normalize_swedish(query).strip().lower()
    radius = max(100.0, float(walk_radius_m))
    matches: dict[int, dict[str, Any]] = {}

    if coords is not None:
        clat, clon = coords
        for s in sites:
            slat, slon = s.get("lat"), s.get("lon")
            if slat is None or slon is None:
                continue
            dist = haversine_m(clat, clon, float(slat), float(slon))
            if dist <= radius:
                dist_int = int(round(dist))
                name_norm = _normalize_swedish(str(s.get("name") or "")).lower()
                is_name_hit = bool(q_norm and not parse_coords_string(query) and q_norm in name_norm)
                matches[int(s["id"])] = {
                    "site_id": int(s["id"]),
                    "site_name": str(s["name"]),
                    "lat": float(slat),
                    "lon": float(slon),
                    "distance_m": dist_int,
                    "walk_minutes": estimate_walk_minutes(dist_int),
                    "match_type": "exact+nearby" if is_name_hit else "nearby",
                }

    # Only fall back to Stockholm-wide name matching when geocoding failed or zero stops were within walk_radius_m
    if not matches and q_norm and not parse_coords_string(query):
        for s in sites:
            name_norm = _normalize_swedish(str(s.get("name") or "")).lower()
            if q_norm in name_norm:
                sid = int(s["id"])
                dist_m: int | None = None
                walk_min: int | None = None
                if coords is not None and s.get("lat") is not None and s.get("lon") is not None:
                    dist_m = int(round(haversine_m(coords[0], coords[1], float(s["lat"]), float(s["lon"]))))
                    walk_min = estimate_walk_minutes(dist_m)
                matches[sid] = {
                    "site_id": sid,
                    "site_name": str(s["name"]),
                    "lat": s.get("lat"),
                    "lon": s.get("lon"),
                    "distance_m": dist_m,
                    "walk_minutes": walk_min,
                    "match_type": "name",
                }

    results = list(matches.values())
    results.sort(
        key=lambda r: (
            r["distance_m"] if r["distance_m"] is not None else 999999,
            r["site_name"].lower(),
        )
    )
    return results[: max(1, int(limit))]


def _parse_sl_timestamp(raw: str | None, reference_now: datetime) -> datetime | None:
    if not raw:
        return None
    cleaned = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # SL Transport returns local Stockholm naive ISO timestamps matching `reference_now`'s tz
        if reference_now.tzinfo is not None:
            dt = dt.replace(tzinfo=reference_now.tzinfo)
    elif reference_now.tzinfo is not None:
        dt = dt.astimezone(reference_now.tzinfo)
    else:
        dt = dt.replace(tzinfo=None)
    return dt


def _minutes_from_display(display: str) -> int | None:
    d = str(display or "").strip().lower()
    if d in {"nu", "now", "0 min"}:
        return 0
    m = re.match(r"^(\d+)\s*min$", d)
    if m:
        return int(m.group(1))
    return None


def parse_sl_departures(
    raw_json: Any,
    now: datetime,
    stop_cfg: dict[str, Any],
    min_walk_time_min: float = 5.0,
    max_results: int = 3,
) -> list[dict[str, Any]]:
    """Filter and normalize SL `/v1/sites/{site_id}/departures` response for one stop."""
    if not isinstance(raw_json, dict) or not isinstance(raw_json.get("departures"), list):
        return []

    raw_modes = stop_cfg.get("transport_modes") or []
    allowed_modes = {str(m).strip().upper() for m in raw_modes if str(m).strip()}
    raw_lines = stop_cfg.get("lines") or []
    allowed_lines = {str(x).strip().upper() for x in raw_lines if str(x).strip()}
    dir_code = stop_cfg.get("direction_code")
    if dir_code is not None and str(dir_code).strip() != "":
        try:
            dir_code = int(dir_code)
        except (TypeError, ValueError):
            dir_code = None
    else:
        dir_code = None

    raw_dests = stop_cfg.get("destination_filter") or []
    dest_keywords = [_normalize_swedish(str(d)).strip().lower() for d in raw_dests if str(d).strip()]

    site_name = str(stop_cfg.get("site_name") or f"Site {stop_cfg.get('site_id', '')}")
    results: list[dict[str, Any]] = []

    for dep in raw_json["departures"]:
        if not isinstance(dep, dict):
            continue
        state_str = str(dep.get("state") or "").strip().upper()
        if state_str == "CANCELLED":
            continue

        line_obj = dep.get("line") if isinstance(dep.get("line"), dict) else {}
        mode = str(line_obj.get("transport_mode") or "").strip().upper()
        if allowed_modes and mode not in allowed_modes:
            continue

        designation = str(line_obj.get("designation") or line_obj.get("id") or "").strip()
        if allowed_lines and designation.upper() not in allowed_lines:
            continue

        dep_dir_code = dep.get("direction_code")
        if dir_code is not None:
            try:
                if int(dep_dir_code) != dir_code:
                    continue
            except (TypeError, ValueError):
                continue

        destination = str(dep.get("destination") or dep.get("direction") or "").strip()
        dest_norm = _normalize_swedish(destination).lower()
        if dest_keywords and not any(kw in dest_norm for kw in dest_keywords):
            continue

        # Compute minutes until departure (prefer expected -> scheduled -> display)
        exp_dt = _parse_sl_timestamp(dep.get("expected"), now) or _parse_sl_timestamp(dep.get("scheduled"), now)
        if exp_dt is not None:
            mins_float = (exp_dt - now).total_seconds() / 60.0
            mins = int(math.floor(mins_float + 0.5))
        else:
            parsed_mins = _minutes_from_display(str(dep.get("display") or ""))
            if parsed_mins is None:
                continue
            mins = parsed_mins

        if mins < float(min_walk_time_min):
            continue

        results.append(
            {
                "site_id": stop_cfg.get("site_id"),
                "site_name": site_name,
                "mode": mode or "BUS",
                "line": designation or "?",
                "destination": destination or "City",
                "destination_ascii": _normalize_swedish(destination or "City"),
                "direction_code": dep_dir_code,
                "minutes": mins,
                "display": str(dep.get("display") or f"{mins} min"),
                "expected": str(dep.get("expected") or dep.get("scheduled") or ""),
            }
        )

    results.sort(key=lambda d: (d["minutes"], d["line"], d["destination"]))
    return results[: max(1, int(max_results))]


def _hhmm_to_minutes(hhmm: str) -> int | None:
    m = TIME_HHMM_RE.match(str(hhmm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def find_active_windows(schedule: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Return all commute schedule windows active at `now` (matching weekday & HH:MM range)."""
    today_code = DAY_NAMES[now.weekday()]
    now_mins = now.hour * 60 + now.minute
    active: list[dict[str, Any]] = []

    for win in schedule:
        if not isinstance(win, dict):
            continue
        raw_days = win.get("days") or list(DAY_NAMES)
        days = {str(d).strip().lower()[:3] for d in raw_days if str(d).strip()}
        if days and today_code not in days:
            continue
        start_m = _hhmm_to_minutes(str(win.get("start_time") or "00:00"))
        end_m = _hhmm_to_minutes(str(win.get("end_time") or "23:59"))
        if start_m is None or end_m is None:
            continue
        if start_m <= end_m:
            in_window = start_m <= now_mins <= end_m
        else:
            # Overnight window (e.g. 23:00 - 01:00)
            in_window = now_mins >= start_m or now_mins <= end_m
        if in_window:
            active.append(win)
    return active


def format_departures_info_line(departures: list[dict[str, Any]]) -> str:
    """Format up to 3 departures into a crisp <= 22-char plain ASCII e-ink info line."""
    if not departures:
        return "SL: NO RIDES"
    first = departures[0]
    same_line_dest = [
        d for d in departures
        if d["line"] == first["line"] and d["destination_ascii"] == first["destination_ascii"]
    ]
    if len(same_line_dest) >= 2:
        times = ",".join(f"{d['minutes']}m" for d in same_line_dest[:3])
        dest_short = first["destination_ascii"][: max(3, 19 - len(first["line"]) - len(times))]
        return sanitize_caption(f"{first['line']} {dest_short} {times}", max_length=22)

    parts = [f"{d['line']} {d['minutes']}m" for d in departures[:3]]
    return sanitize_caption(" | ".join(parts), max_length=22)


def format_departures_caption(departures: list[dict[str, Any]], window_name: str = "") -> str:
    """Format a compact <= 70-char plain ASCII fallback caption for the 2.13-inch display."""
    if not departures:
        return "No catchable SL departures in your commute window right now."
    first = departures[0]
    mode_word = {
        "SHIP": "Ferry",
        "METRO": "Metro",
        "BUS": "Bus",
        "TRAIN": "Train",
        "TRAM": "Tram",
    }.get(first["mode"], "SL")
    same = [
        d for d in departures
        if d["line"] == first["line"] and d["destination_ascii"] == first["destination_ascii"]
    ]
    if len(same) >= 2:
        times = ", ".join(f"{d['minutes']}m" for d in same[:3])
        raw = f"{mode_word} {first['line']} to {first['destination_ascii']}: {times}."
    else:
        chunks = [f"{d['line']} {d['destination_ascii'][:10]} ({d['minutes']}m)" for d in departures[:2]]
        raw = f"Next SL: {', '.join(chunks)}."
    return sanitize_caption(raw, max_length=70)


class Plugin(BasePlugin):
    """Customizable Stockholm SL Transit commuter plugin."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._last_departures_cache: dict[str, Any] = {}  # key -> {fetched_at, departures}

    def _config_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("config_path"):
            return Path(str(settings["config_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "stockholm_transit_config.json"
        return self.plugin_dir.parent.parent / "data" / "stockholm_transit_config.json"

    def _sites_cache_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("sites_cache_path"):
            return Path(str(settings["sites_cache_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "stockholm_transit_sites.json"
        return self.plugin_dir.parent.parent / "data" / "stockholm_transit_sites.json"

    def _load_config(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._config_file(settings)
        default_cfg: dict[str, Any] = {
            "version": 1,
            "home_address": str((settings or {}).get("home_address") or ""),
            "home_coords": (settings or {}).get("home_coords"),
            "selected_window_index": 0,
            "last_search_query": "",
            "last_search_coords": None,
            "last_search_results": [],
            "schedule": json.loads(json.dumps(DEFAULT_SCHEDULE)),
        }
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = dict(default_cfg)
                    merged.update(raw)
                    if not isinstance(merged.get("schedule"), list):
                        merged["schedule"] = json.loads(json.dumps(DEFAULT_SCHEDULE))
                    return merged
            except Exception as exc:
                logger.warning("Failed to read stockholm_transit config %s: %s", path, exc)

        # Allow inline schedule passed via settings (e.g. config.yaml or unit tests)
        if settings and isinstance(settings.get("schedule"), list) and settings["schedule"]:
            default_cfg["schedule"] = settings["schedule"]
        return default_cfg

    def _save_config(self, cfg: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._config_file(settings), cfg)

    def _request_headers(self, settings: dict[str, Any] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "ByteSloth-SLTransit/1.0"}
        api_key = str((settings or {}).get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _load_or_fetch_sites_sync(self, settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Load compact SL sites cache (7-day TTL) or download once on demand."""
        cache_path = self._sites_cache_file(settings)
        now_utc = datetime.now(timezone.utc)
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                fetched = datetime.fromisoformat(str(cached.get("fetched_at", "")).replace("Z", "+00:00"))
                if fetched.tzinfo is None:
                    fetched = fetched.replace(tzinfo=timezone.utc)
                if (now_utc - fetched).total_seconds() < SITES_CACHE_TTL_DAYS * 86400 and isinstance(cached.get("sites"), list):
                    return cached["sites"]
            except Exception:
                pass

        with httpx.Client(headers=self._request_headers(settings), follow_redirects=True) as client:
            resp = client.get(SL_SITES_URL, timeout=10.0)
            resp.raise_for_status()
            compact = compact_sites_payload(resp.json())

        if compact:
            atomic_write_json(
                cache_path,
                {"fetched_at": now_utc.isoformat(), "sites": compact},
            )
        return compact

    def _geocode_address_sync(self, query: str) -> tuple[float, float] | None:
        """Geocode a Stockholm address/area into (lat, lon) via Nominatim (best-effort)."""
        direct = parse_coords_string(query)
        if direct is not None:
            return direct
        q = str(query or "").strip()
        if not q:
            return None
        search_q = q if "stockholm" in q.lower() or "sweden" in q.lower() else f"{q}, Stockholm, Sweden"
        try:
            with httpx.Client(
                headers={"User-Agent": "ByteSloth-SLTransit/1.0 (local-homelab)"},
                follow_redirects=True,
            ) as client:
                resp = client.get(
                    NOMINATIM_URL,
                    params={"q": search_q, "format": "json", "limit": 1},
                    timeout=HTTP_TIMEOUT,
                )
                resp.raise_for_status()
                items = resp.json()
                if isinstance(items, list) and items:
                    return (float(items[0]["lat"]), float(items[0]["lon"]))
        except Exception as exc:
            logger.debug("Nominatim geocode skipped for %r: %s", q, exc)
        return None

    async def _fetch_stop_departures(
        self,
        client: httpx.AsyncClient,
        stop_cfg: dict[str, Any],
        now: datetime,
        min_walk_time_min: float,
        max_results: int,
        settings: dict[str, Any],
    ) -> list[dict[str, Any]]:
        site_id = stop_cfg.get("site_id")
        if site_id is None:
            return []
        url = SL_DEPARTURES_URL.format(site_id=int(site_id))
        params: dict[str, Any] = {}
        modes = [str(m).strip().upper() for m in (stop_cfg.get("transport_modes") or []) if str(m).strip()]
        if len(modes) == 1 and modes[0] in VALID_MODES:
            params["transport"] = modes[0]
        api_key = str(settings.get("api_key") or "").strip()
        if api_key:
            params["key"] = api_key

        cache_key = f"{site_id}:{','.join(sorted(modes))}"
        try:
            resp = await client.get(url, params=params, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            parsed = parse_sl_departures(
                resp.json(),
                now=now,
                stop_cfg=stop_cfg,
                min_walk_time_min=min_walk_time_min,
                max_results=max_results,
            )
            self._last_departures_cache[cache_key] = {
                "fetched_at": now,
                "raw": resp.json(),
            }
            return parsed
        except Exception as exc:
            logger.debug("SL departures fetch failed for site %s: %s", site_id, exc)
            # Graceful offline fallback: re-evaluate cached response against current `now` if < 15m old
            cached = self._last_departures_cache.get(cache_key)
            if cached and (now - cached["fetched_at"]).total_seconds() <= 900:
                return parse_sl_departures(
                    cached["raw"],
                    now=now,
                    stop_cfg=stop_cfg,
                    min_walk_time_min=min_walk_time_min,
                    max_results=max_results,
                )
            return []

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        cfg = self._load_config(settings)
        schedule = cfg.get("schedule") or []
        active_windows = find_active_windows(schedule, now)
        if not active_windows:
            # Outside personal commute schedule -> stay dormant with zero SL API calls!
            return None

        # Collect configured stops with resolved site_id across active windows
        active_win = active_windows[0]
        stops: list[dict[str, Any]] = []
        for win in active_windows:
            for st in win.get("stops") or []:
                if isinstance(st, dict) and st.get("site_id") is not None:
                    stops.append(st)

        if not stops:
            return None

        min_walk = max(0.0, float(settings.get("min_walk_time_min", 5)))
        max_results = max(1, min(6, int(settings.get("max_results", 3))))
        poll_active = max(30, int(settings.get("poll_interval_active_sec", 60)))

        all_departures: list[dict[str, Any]] = []
        raw_by_site: dict[int, Any] = {}
        async with httpx.AsyncClient(
            headers=self._request_headers(settings),
            follow_redirects=True,
        ) as client:
            for stop_cfg in stops[:10]:
                sid = int(stop_cfg["site_id"])
                if sid in raw_by_site:
                    deps = parse_sl_departures(
                        raw_by_site[sid],
                        now=now,
                        stop_cfg=stop_cfg,
                        min_walk_time_min=min_walk,
                        max_results=max_results,
                    )
                else:
                    deps = await self._fetch_stop_departures(
                        client,
                        stop_cfg=stop_cfg,
                        now=now,
                        min_walk_time_min=min_walk,
                        max_results=max_results,
                        settings=settings,
                    )
                    modes = [str(m).strip().upper() for m in (stop_cfg.get("transport_modes") or []) if str(m).strip()]
                    cache_key = f"{sid}:{','.join(sorted(modes))}"
                    # Only share raw response across same-site entries if unfiltered by API transport param
                    if len(modes) != 1 and cache_key in self._last_departures_cache:
                        raw_by_site[sid] = self._last_departures_cache[cache_key]["raw"]
                all_departures.extend(deps)

        all_departures.sort(key=lambda d: (d["minutes"], d["line"], d["destination"]))
        top = all_departures[:max_results]
        if not top:
            return None

        soonest = top[0]
        badge = MODE_BADGE_MAP.get(soonest["mode"], "SL TRANSIT")
        info_line = format_departures_info_line(top)
        fallback_caption = format_departures_caption(top, window_name=str(active_win.get("name") or ""))

        if soonest["minutes"] <= min_walk + 4:
            emotion = "hurry_catch"
        elif soonest["mode"] == "SHIP":
            # Playfully rotate between Pirate Sloth, Ship-Helm Captain, and Coffee Captain
            ship_moods = ("ferry_pirate", "captain_wheel", "ferry_commute")
            slot = (now.timetuple().tm_yday + (now.hour // 3)) % len(ship_moods)
            emotion = ship_moods[slot]
        elif soonest["mode"] == "BUS":
            emotion = "bus_driver"
        elif soonest["mode"] in {"METRO", "TRAIN", "TRAM"}:
            emotion = "metro_conductor" if soonest["minutes"] < 20 else "transit_chill"
        elif soonest["minutes"] >= 20:
            emotion = "transit_chill"
        else:
            emotion = "bus_metro_wait"

        lines_desc = "; ".join(
            f"{d['mode']} {d['line']} -> {d['destination_ascii']} in {d['minutes']} min ({d['site_name']})"
            for d in top
        )
        sig = f"sl:{soonest['site_id']}:{soonest['line']}:{soonest['minutes']}"
        return PluginContext(
            badge=badge,
            summary=f"Commute window '{active_win.get('name', 'Commute')}': {lines_desc}.",
            details=(
                f"Active Stockholm SL commute departures (min walk {int(min_walk)}m): {lines_desc}. "
                f"MUST choose emotion='{emotion}' for this ride. "
                "Give a helpful, in-character commuter heads-up in <= 70 plain ASCII chars."
            ),
            preferred_emotion=emotion,
            info_line=info_line,
            event_signature=sig,
            live_poll_seconds=poll_active,
            stat_deltas=(
                {"fitness": 3, "restfulness": -4, "stress": 5}
                if emotion == "hurry_catch"
                else {"fitness": 3, "restfulness": -2, "focus": 2}
            ),
            ambient_data={
                "transit_window": str(active_win.get("name") or "Commute"),
                "next_line": soonest["line"],
                "next_destination": soonest["destination_ascii"],
                "next_minutes": soonest["minutes"],
                "next_mode": soonest["mode"],
            },
            fallback_captions=[
                fallback_caption,
                f"Grab your coat! Line {soonest['line']} in {soonest['minutes']}m.",
            ],
        )

    # ---- Interactive Admin Dashboard (`ui_panel: two_column_tracker`) & Setup Helpers ----

    def _fetch_site_routes_sync(
        self, site_ids: list[int], settings: dict[str, Any] | None = None
    ) -> dict[int, dict[str, Any]]:
        """Concurrently fetch upcoming routes/modes using a shared keep-alive HTTP client."""
        headers = self._request_headers(settings)
        api_key = str((settings or {}).get("api_key") or "").strip()
        ids_to_query = [int(s) for s in site_ids[:12]]
        if not ids_to_query:
            return {}

        out: dict[int, dict[str, Any]] = {}
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        with httpx.Client(headers=headers, follow_redirects=True, limits=limits, timeout=8.0) as client:
            def _one(sid: int) -> tuple[int, dict[str, Any]]:
                url = SL_DEPARTURES_URL.format(site_id=int(sid))
                params: dict[str, Any] = {"forecast": 120}
                if api_key:
                    params["key"] = api_key
                try:
                    resp = client.get(url, params=params)
                    resp.raise_for_status()
                    info = summarize_site_routes(resp.json())
                    info["routes_loaded"] = True
                    info["routes_schema"] = ROUTES_SCHEMA_VERSION
                    return sid, info
                except Exception as exc:
                    logger.debug("Route enrichment skipped for site %s: %s", sid, exc)
                    return sid, {
                        "modes": [],
                        "routes": [],
                        "routes_text": "",
                        "routes_loaded": False,
                        "routes_schema": 0,
                    }

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(ids_to_query))) as pool:
                for sid, info in pool.map(_one, ids_to_query):
                    out[sid] = info
        return out

    def discover_nearby_stops(
        self,
        query: str,
        settings: dict[str, Any] | None = None,
        sites_override: list[dict[str, Any]] | None = None,
        coords_override: tuple[float, float] | None = None,
        enrich_routes: bool = True,
    ) -> dict[str, Any]:
        """Address-first nearby SL stop discovery with live routes & walk minutes."""
        walk_radius_m = float((settings or {}).get("walk_radius_m", 800))
        sites = sites_override if sites_override is not None else self._load_or_fetch_sites_sync(settings)
        coords = coords_override if coords_override is not None else self._geocode_address_sync(query)
        results = find_nearby_sites(
            sites=sites,
            query=query,
            coords=coords,
            walk_radius_m=walk_radius_m,
            limit=12,
        )
        if enrich_routes and results:
            route_map = self._fetch_site_routes_sync(
                [int(r["site_id"]) for r in results[:12]],
                settings=settings,
            )
            for r in results:
                info = route_map.get(int(r["site_id"])) or {}
                r["modes"] = info.get("modes") or []
                r["routes"] = info.get("routes") or []
                r["routes_text"] = info.get("routes_text") or ""
                r["routes_loaded"] = bool(info.get("routes_loaded", False))
                r["routes_schema"] = int(info.get("routes_schema", 0))

        cfg = self._load_config(settings)
        cfg["home_address"] = str(query or "").strip()
        if coords is not None:
            cfg["home_coords"] = [round(coords[0], 6), round(coords[1], 6)]
        cfg["last_search_query"] = str(query or "").strip()
        cfg["last_search_coords"] = [round(coords[0], 6), round(coords[1], 6)] if coords else None
        cfg["last_search_results"] = results
        self._save_config(cfg, settings)
        return {"coords": coords, "results": results}

    @staticmethod
    def _stop_signature(stop: dict[str, Any]) -> tuple[Any, ...]:
        sid = int(stop.get("site_id", -1))
        modes = tuple(sorted(str(m).strip().upper() for m in (stop.get("transport_modes") or []) if str(m).strip()))
        lines = tuple(sorted(str(x).strip().upper() for x in (stop.get("lines") or []) if str(x).strip()))
        raw_dir = stop.get("direction_code")
        try:
            dcode = int(raw_dir) if raw_dir is not None and str(raw_dir).strip() != "" else None
        except (TypeError, ValueError):
            dcode = None
        return (sid, modes, lines, dcode)

    def get_ui_state(self, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
        """Return generic declarative `two_column_tracker` JSON view for the SL Transit tab."""
        cfg = self._load_config(settings)
        schedule: list[dict[str, Any]] = cfg.get("schedule") or []
        sel_idx = max(0, min(len(schedule) - 1, int(cfg.get("selected_window_index", 0)))) if schedule else 0
        active_now = find_active_windows(schedule, now)
        total_stops = sum(len(w.get("stops") or []) for w in schedule)
        walk_radius_m = int(float(settings.get("walk_radius_m", 800)))
        min_walk = int(float(settings.get("min_walk_time_min", 5)))

        # Auto-backfill live routes once for any cached results missing the latest route schema
        cached_results: list[dict[str, Any]] = cfg.get("last_search_results") or []
        unloaded_ids = [
            int(r["site_id"])
            for r in cached_results[:12]
            if r.get("site_id") is not None
            and (not r.get("routes_loaded") or int(r.get("routes_schema", 0)) < ROUTES_SCHEMA_VERSION)
        ]
        if unloaded_ids:
            try:
                route_map = self._fetch_site_routes_sync(unloaded_ids, settings=settings)
                changed = False
                for r in cached_results:
                    info = route_map.get(int(r.get("site_id", -1)))
                    if info and info.get("routes_loaded"):
                        r["modes"] = info.get("modes") or []
                        r["routes"] = info.get("routes") or []
                        r["routes_text"] = info.get("routes_text") or ""
                        r["routes_loaded"] = True
                        r["routes_schema"] = ROUTES_SCHEMA_VERSION
                        changed = True
                if changed:
                    cfg["last_search_results"] = cached_results
                    self._save_config(cfg, settings)
            except Exception as exc:
                logger.debug("Auto route backfill skipped: %s", exc)

        if total_stops == 0:
            status_text = "No Stops Configured Yet"
            status_tone = "muted"
            badge = "SETUP"
        elif active_now:
            status_text = f"Active: {active_now[0].get('name', 'Commute')}"
            status_tone = "ok"
            badge = "LIVE"
        else:
            status_text = f"Idle ({len(schedule)} window(s), {total_stops} stop(s))"
            status_tone = "ok"
            badge = str(total_stops)

        selected_win = schedule[sel_idx] if schedule else None
        selected_win_name = (
            str(selected_win.get("name") or f"Window #{sel_idx + 1}")
            if selected_win is not None
            else "new Commute Window"
        )
        existing_sig_to_idx: dict[tuple[Any, ...], int] = {
            self._stop_signature(st): s_idx
            for s_idx, st in enumerate((selected_win.get("stops") or []) if selected_win else [])
            if isinstance(st, dict)
        }

        # Left Panel: Address/Area Search Card + Clickable Nearby SL Stops & Route Cards
        left_items: list[dict[str, Any]] = [
            {
                "id": "sl_stop_search",
                "title": "Discover Nearby SL Stops",
                "meta": (
                    f"Enter a Stockholm address, area, or lat,lon (radius: {walk_radius_m}m). "
                    f"Click any transport mode or route below to add it to: {selected_win_name}."
                ),
                "tags": [{"text": f"RADIUS {walk_radius_m}m", "tone": "muted"}],
                "input": {
                    "key": "query",
                    "placeholder": "e.g. Nacka strand, Slussen, or 59.314,18.163",
                    "value": cfg.get("last_search_query") or cfg.get("home_address") or "",
                    "max_length": 80,
                },
                "actions": [
                    {
                        "name": "search_stops",
                        "label": "Search Nearby Stops",
                        "style": "primary",
                        "include_input": True,
                        "payload": {},
                    }
                ],
            }
        ]

        for r in cached_results[:12]:
            sid = int(r["site_id"])
            sname = str(r.get("site_name") or f"Site {sid}")
            dist = r.get("distance_m")
            walk_min = r.get("walk_minutes")
            if walk_min is None and dist is not None:
                walk_min = estimate_walk_minutes(dist)
            walk_lbl = f"~{walk_min} min walk" if walk_min is not None else "name match"
            modes = [m for m in (r.get("modes") or []) if m in VALID_MODES]
            routes = [rt for rt in (r.get("routes") or []) if isinstance(rt, dict)]

            tags = [{"text": m, "tone": "ok"} for m in modes[:4]]
            tags.append({"text": f"ID {sid}", "tone": "muted"})

            meta_bits: list[str] = []
            if dist is not None:
                meta_bits.append(f"{dist}m away")
            if routes:
                meta_bits.append(f"{len(routes)} live route(s) below — click any to add")
            elif r.get("routes_loaded"):
                meta_bits.append("No departures in next 2h — pick a transport type button below")
            else:
                meta_bits.append("Click Search Nearby Stops to load live routes, or pick a mode below")

            # Clickable transport type buttons (zero text typing!)
            mode_buttons_list = modes if modes else list(VALID_MODES)
            card_actions: list[dict[str, Any]] = []
            for mode in mode_buttons_list:
                sig = (sid, (mode,), (), None)
                if sig in existing_sig_to_idx:
                    card_actions.append(
                        {
                            "name": "remove_stop",
                            "label": f"✓ All {mode}",
                            "style": "secondary",
                            "payload": {"window_index": sel_idx, "stop_index": existing_sig_to_idx[sig]},
                        }
                    )
                else:
                    card_actions.append(
                        {
                            "name": "add_stop",
                            "label": f"+ All {mode}",
                            "style": "secondary" if routes else "primary",
                            "payload": {
                                "window_index": sel_idx,
                                "site_id": sid,
                                "site_name": sname,
                                "transport_modes": [mode],
                            },
                        }
                    )

            # Clickable per-route sub-rows right inside the stop card (up to 30 routes for busy hubs)
            sub_items: list[dict[str, Any]] = []
            for rt in routes[:30]:
                rmode = str(rt.get("mode") or "").upper()
                rline = str(rt.get("line") or "").strip()
                rdest = str(rt.get("destination") or "").strip()
                rdir = rt.get("direction_code")
                other_dests = [d for d in (rt.get("destinations") or []) if d and d != rdest]
                sig = (sid, (rmode,), (rline.upper(),), rdir)
                already_idx = existing_sig_to_idx.get(sig)
                title_str = f"{rmode} {rline}" + (f" -> {rdest}" if rdest else "")
                meta_str = f"(also {', '.join(other_dests)})" if other_dests else ""
                if already_idx is not None:
                    sub_action = {
                        "name": "remove_stop",
                        "label": "✓ Added",
                        "style": "secondary",
                        "payload": {"window_index": sel_idx, "stop_index": already_idx},
                    }
                else:
                    sub_action = {
                        "name": "add_stop",
                        "label": "+ Add",
                        "style": "primary",
                        "payload": {
                            "window_index": sel_idx,
                            "site_id": sid,
                            "site_name": sname,
                            "transport_modes": [rmode],
                            "lines": [rline],
                            "direction_code": rdir,
                            "destination_filter": [rdest] if rdest else [],
                        },
                    }
                sub_items.append(
                    {
                        "title": title_str,
                        "meta": meta_str,
                        "online": already_idx is not None,
                        "actions": [sub_action],
                    }
                )

            item_dict: dict[str, Any] = {
                "id": f"site_{sid}",
                "title": sname,
                "time_label": walk_lbl,
                "meta": " · ".join(meta_bits),
                "tags": tags,
                "actions": card_actions,
            }
            if sub_items:
                item_dict["sub_items"] = sub_items
            left_items.append(item_dict)

        # Right Panel: Schedule Windows + Configured Stops (100% button-driven)
        right_items: list[dict[str, Any]] = []
        for idx, win in enumerate(schedule):
            wname = str(win.get("name") or f"Commute #{idx + 1}")
            day_label = _day_preset_label(win.get("days") or [])
            st_time = str(win.get("start_time") or "09:00")
            en_time = str(win.get("end_time") or "10:00")
            is_sel = idx == sel_idx
            is_live = win in active_now

            tags: list[dict[str, str]] = []
            if is_live:
                tags.append({"text": "ACTIVE NOW", "tone": "ok"})
            if is_sel:
                tags.append({"text": "TARGET FOR ADD", "tone": "ok"})

            sub_items: list[dict[str, Any]] = []
            for s_idx, stop in enumerate(win.get("stops") or []):
                sname = str(stop.get("site_name") or f"Site {stop.get('site_id')}")
                modes_list = [str(m).upper() for m in (stop.get("transport_modes") or []) if str(m).strip()]
                lines_list = [str(x).strip() for x in (stop.get("lines") or []) if str(x).strip()]
                dest_list = [str(d).strip() for d in (stop.get("destination_filter") or []) if str(d).strip()]
                if lines_list:
                    route_label = f"{'/'.join(modes_list) or 'SL'} {','.join(lines_list)}"
                    if dest_list:
                        route_label += f" -> {', '.join(dest_list)}"
                else:
                    route_label = f"All {', '.join(modes_list)}" if modes_list else "All transit"
                sub_items.append(
                    {
                        "title": f"{sname} — {route_label}",
                        "meta": f"(ID {stop.get('site_id')})",
                        "actions": [
                            {
                                "name": "remove_stop",
                                "label": "Remove",
                                "style": "ghost",
                                "payload": {"window_index": idx, "stop_index": s_idx},
                            },
                        ],
                    }
                )

            win_actions: list[dict[str, Any]] = [
                {
                    "name": "adjust_window_time",
                    "label": "Start -30m",
                    "style": "ghost",
                    "payload": {"window_index": idx, "field": "start_time", "delta": -30},
                },
                {
                    "name": "adjust_window_time",
                    "label": "Start +30m",
                    "style": "ghost",
                    "payload": {"window_index": idx, "field": "start_time", "delta": 30},
                },
                {
                    "name": "adjust_window_time",
                    "label": "End -30m",
                    "style": "ghost",
                    "payload": {"window_index": idx, "field": "end_time", "delta": -30},
                },
                {
                    "name": "adjust_window_time",
                    "label": "End +30m",
                    "style": "ghost",
                    "payload": {"window_index": idx, "field": "end_time", "delta": 30},
                },
                {
                    "name": "cycle_window_days",
                    "label": f"Days: {day_label}",
                    "style": "secondary",
                    "payload": {"window_index": idx},
                },
            ]
            if not is_sel:
                win_actions.append(
                    {
                        "name": "select_window",
                        "label": "Set Target",
                        "style": "primary",
                        "payload": {"window_index": idx},
                    }
                )
            win_actions.append(
                {
                    "name": "remove_window",
                    "label": "Delete Window",
                    "style": "ghost",
                    "payload": {"window_index": idx},
                }
            )

            right_items.append(
                {
                    "id": f"win_{idx}",
                    "title": wname,
                    "online": is_live,
                    "time_label": f"{st_time}-{en_time}",
                    "meta": f"{day_label} · {len(win.get('stops') or [])} route(s)",
                    "tags": tags,
                    "actions": win_actions,
                    "sub_items": sub_items,
                }
            )

        right_items.append(
            {
                "id": "add_new_window",
                "title": "Add Commute Window",
                "meta": "Pick a 1-click preset below, then fine-tune its hours with +/-30m buttons.",
                "actions": [
                    {
                        "name": "add_window_preset",
                        "label": "+ Morning 07:30-09:30",
                        "style": "secondary",
                        "payload": {"preset": "morning"},
                    },
                    {
                        "name": "add_window_preset",
                        "label": "+ Late AM 09:00-10:30",
                        "style": "secondary",
                        "payload": {"preset": "late_morning"},
                    },
                    {
                        "name": "add_window_preset",
                        "label": "+ Evening 16:30-18:30",
                        "style": "secondary",
                        "payload": {"preset": "evening"},
                    },
                    {
                        "name": "add_window_preset",
                        "label": "+ Weekend 10:00-13:00",
                        "style": "secondary",
                        "payload": {"preset": "weekend"},
                    },
                ],
            }
        )

        return {
            "badge": badge,
            "status_text": status_text,
            "status_tone": status_tone,
            "show_setup_guide": total_stops == 0,
            "meta": [
                {"label": "Home Area", "value": cfg.get("home_address") or "--"},
                {"label": "Walk Radius", "value": f"{walk_radius_m}m"},
                {"label": "Min Walk Cutoff", "value": f"{min_walk} min"},
                {"label": "Schedule Windows", "value": str(len(schedule))},
                {"label": "Configured Stops", "value": str(total_stops)},
            ],
            "banner": None,
            "left_count": f"{len(cfg.get('last_search_results') or [])} found",
            "left_empty": "Enter an address or area above and click Search Nearby Stops.",
            "left_items": left_items,
            "right_count": f"{total_stops} stop(s)",
            "right_empty": "No commute windows yet.",
            "right_items": right_items,
            "custom_data": {
                "home_address": cfg.get("home_address") or "",
                "last_search_query": cfg.get("last_search_query") or cfg.get("home_address") or "",
                "walk_radius_m": walk_radius_m,
                "min_walk_time_min": min_walk,
                "selected_window_index": sel_idx,
                "active_window_indices": [i for i, w in enumerate(schedule) if w in active_now],
                "stops_results": cached_results[:12],
                "schedule": schedule,
            },
        }

    @staticmethod
    def _parse_window_spec(spec: str, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
        fb = fallback or {
            "name": "Commute",
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "start_time": "09:00",
            "end_time": "10:00",
            "stops": [],
        }
        parts = [p.strip() for p in str(spec or "").split("|")]
        name = sanitize_caption(parts[0], max_length=48) if len(parts) >= 1 and parts[0] else fb["name"]
        days = fb["days"]
        if len(parts) >= 2 and parts[1]:
            parsed_days = [
                d.strip().lower()[:3]
                for d in parts[1].split(",")
                if d.strip().lower()[:3] in DAY_NAMES
            ]
            if parsed_days:
                days = parsed_days
        start_t, end_t = fb["start_time"], fb["end_time"]
        if len(parts) >= 3 and "-" in parts[2]:
            s_raw, e_raw = [x.strip() for x in parts[2].split("-", 1)]
            if _hhmm_to_minutes(s_raw) is not None and _hhmm_to_minutes(e_raw) is not None:
                start_t, end_t = s_raw, e_raw
        return {
            "name": name,
            "days": days,
            "start_time": start_t,
            "end_time": end_t,
            "stops": list(fb.get("stops") or []),
        }

    def handle_action(
        self,
        action: str,
        payload: dict[str, Any],
        now: datetime,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatch declarative Admin Dashboard actions for `stockholm_transit`."""
        cfg = self._load_config(settings)
        schedule: list[dict[str, Any]] = cfg.get("schedule")
        if not isinstance(schedule, list):
            schedule = []
            cfg["schedule"] = schedule

        if action == "search_stops":
            query = str(payload.get("query") or "").strip()
            if not query:
                raise ValueError("Please enter an address, neighborhood, or lat,lon.")
            res = self.discover_nearby_stops(query, settings=settings)
            msg = f"Found {len(res['results'])} SL stop(s) for '{query}'"

        elif action == "add_stop":
            if not schedule:
                tpl = WINDOW_PRESETS["morning"]
                schedule.append(
                    {
                        "name": tpl["name"],
                        "days": list(tpl["days"]),
                        "start_time": tpl["start_time"],
                        "end_time": tpl["end_time"],
                        "stops": [],
                    }
                )
                cfg["selected_window_index"] = 0
            widx = max(0, min(len(schedule) - 1, int(payload.get("window_index", cfg.get("selected_window_index", 0)))))
            sid = int(payload["site_id"])
            sname = str(payload.get("site_name") or f"Site {sid}").strip()

            raw_modes = payload.get("transport_modes")
            if isinstance(raw_modes, list):
                modes = [str(m).strip().upper() for m in raw_modes if str(m).strip().upper() in VALID_MODES]
            else:
                modes = [
                    m.strip().upper()
                    for m in re.split(r"[,;\s]+", str(raw_modes or ""))
                    if m.strip().upper() in VALID_MODES
                ]

            raw_lines = payload.get("lines")
            if isinstance(raw_lines, list):
                lines = [str(x).strip() for x in raw_lines if str(x).strip()]
            else:
                lines = [x.strip() for x in re.split(r"[,;\s]+", str(raw_lines or "")) if x.strip()]

            raw_dests = payload.get("destination_filter")
            if isinstance(raw_dests, list):
                dests = [str(x).strip() for x in raw_dests if str(x).strip()]
            else:
                dests = [x.strip() for x in str(raw_dests or "").split(",") if x.strip()]

            raw_dir = payload.get("direction_code")
            try:
                dir_code = int(raw_dir) if raw_dir is not None and str(raw_dir).strip() != "" else None
            except (TypeError, ValueError):
                dir_code = None

            new_entry = {
                "site_id": sid,
                "site_name": sname,
                "transport_modes": modes,
                "lines": lines,
                "direction_code": dir_code,
                "destination_filter": dests,
            }
            new_sig = self._stop_signature(new_entry)
            stops = [
                s for s in (schedule[widx].get("stops") or [])
                if self._stop_signature(s) != new_sig
            ]
            stops.append(new_entry)
            schedule[widx]["stops"] = stops
            self._save_config(cfg, settings)
            route_desc = (
                f"{'/'.join(modes)} {','.join(lines)}" + (f" -> {dests[0]}" if dests else "")
                if lines
                else (", ".join(modes) or "ALL")
            )
            msg = f"Added {sname} ({route_desc}) to {schedule[widx]['name']}"

        elif action == "remove_stop":
            widx = int(payload.get("window_index", 0))
            sidx = int(payload.get("stop_index", -1))
            if 0 <= widx < len(schedule):
                stops = schedule[widx].get("stops") or []
                if 0 <= sidx < len(stops):
                    removed = stops.pop(sidx)
                    self._save_config(cfg, settings)
                    msg = f"Removed {removed.get('site_name', 'stop')}"
                else:
                    msg = "Stop not found"
            else:
                msg = "Window not found"

        elif action == "add_window_preset":
            preset_key = str(payload.get("preset") or "evening").strip().lower()
            tpl = WINDOW_PRESETS.get(preset_key) or WINDOW_PRESETS["evening"]
            new_win = {
                "name": tpl["name"],
                "days": list(tpl["days"]),
                "start_time": tpl["start_time"],
                "end_time": tpl["end_time"],
                "stops": [],
            }
            schedule.append(new_win)
            cfg["selected_window_index"] = len(schedule) - 1
            self._save_config(cfg, settings)
            msg = f"Added '{new_win['name']}' ({new_win['start_time']}-{new_win['end_time']})"

        elif action == "update_window":
            if not schedule:
                msg = "No commute window to update"
            else:
                widx = max(0, min(len(schedule) - 1, int(payload.get("window_index", 0))))
                win = schedule[widx]
                if "start_time" in payload and _hhmm_to_minutes(str(payload["start_time"])) is not None:
                    win["start_time"] = str(payload["start_time"]).strip()
                if "end_time" in payload and _hhmm_to_minutes(str(payload["end_time"])) is not None:
                    win["end_time"] = str(payload["end_time"]).strip()
                if "days" in payload and isinstance(payload["days"], list):
                    valid_days = [
                        str(d).strip().lower()[:3]
                        for d in payload["days"]
                        if str(d).strip().lower()[:3] in DAY_NAMES
                    ]
                    if valid_days:
                        # Keep canonical Mon..Sun order
                        day_set = set(valid_days)
                        win["days"] = [d for d in DAY_NAMES if d in day_set]
                if "name" in payload and str(payload["name"]).strip():
                    win["name"] = sanitize_caption(str(payload["name"]).strip(), max_length=48)
                self._save_config(cfg, settings)
                msg = f"Saved '{win['name']}' ({win['start_time']}-{win['end_time']})"

        elif action == "adjust_window_time":
            if not schedule:
                msg = "No commute window to adjust"
            else:
                widx = max(0, min(len(schedule) - 1, int(payload.get("window_index", 0))))
                field = str(payload.get("field") or "start_time")
                if field not in {"start_time", "end_time"}:
                    raise ValueError(f"Invalid window time field: {field!r}")
                delta = int(payload.get("delta", 30))
                win = schedule[widx]
                new_val = _shift_hhmm(str(win.get(field) or "09:00"), delta)
                win[field] = new_val
                # Keep end_time at least 30m after start_time
                st_m = _hhmm_to_minutes(str(win.get("start_time") or "09:00")) or 540
                en_m = _hhmm_to_minutes(str(win.get("end_time") or "10:00")) or 600
                if en_m <= st_m:
                    if field == "start_time":
                        win["end_time"] = _minutes_to_hhmm(st_m + 30)
                    else:
                        win["start_time"] = _minutes_to_hhmm(max(0, en_m - 30))
                self._save_config(cfg, settings)
                msg = f"Updated '{win['name']}' to {win['start_time']}-{win['end_time']}"

        elif action == "cycle_window_days":
            if not schedule:
                msg = "No commute window to update"
            else:
                widx = max(0, min(len(schedule) - 1, int(payload.get("window_index", 0))))
                win = schedule[widx]
                cur_label = _day_preset_label(win.get("days") or [])
                cur_pos = next((i for i, (lbl, _) in enumerate(DAY_PRESETS) if lbl == cur_label), -1)
                next_label, next_days = DAY_PRESETS[(cur_pos + 1) % len(DAY_PRESETS)]
                win["days"] = list(next_days)
                self._save_config(cfg, settings)
                msg = f"Set '{win['name']}' days to {next_label}"

        elif action == "select_window":
            if not schedule:
                msg = "No commute windows configured"
            else:
                widx = max(0, min(len(schedule) - 1, int(payload.get("window_index", 0))))
                cfg["selected_window_index"] = widx
                self._save_config(cfg, settings)
                msg = f"Target window set to '{schedule[widx]['name']}'"

        elif action == "remove_window":
            widx = int(payload.get("window_index", 0))
            if 0 <= widx < len(schedule):
                removed = schedule.pop(widx)
                cfg["selected_window_index"] = (
                    max(0, min(int(cfg.get("selected_window_index", 0)), len(schedule) - 1))
                    if schedule
                    else 0
                )
                self._save_config(cfg, settings)
                msg = f"Deleted window '{removed.get('name', 'window')}'"
            else:
                msg = "Window not found"

        else:
            raise ValueError(f"Unknown stockholm_transit action: {action!r}")

        return {
            "message": msg,
            "view": self.get_ui_state(now, settings),
        }

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="sl_bus_driver",
                label="SL: Bus Driver",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SL BUS",
                    summary="Commute window 'Evening commute': BUS 25M -> Glasbruksgatan in 11 min (Nacka trafikplats).",
                    details="Sloth is behind the wheel of bus 25M! Next buses in 11 min and 26 min.",
                    preferred_emotion="bus_driver",
                    info_line="25M Glasbr 11m,26m",
                    fallback_captions=["All aboard! Bus 25M to Glasbruksgatan in 11m, 26m."],
                ),
            ),
            Scenario(
                id="sl_ferry_pirate",
                label="SL: Ferry Pirate",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SL FERRY",
                    summary="Commute window 'Morning office commute': SHIP 80 -> Nybroplan in 12 min (Nacka strand).",
                    details="Ahoy! Pirate Sloth says ferry 80 to Nybroplan departs in 12 min, then 42 min.",
                    preferred_emotion="ferry_pirate",
                    info_line="80 Nybropl 12m,42m",
                    fallback_captions=["Ahoy! Ferry 80 to Nybroplan sets sail in 12m, 42m!"],
                ),
            ),
            Scenario(
                id="sl_captain_wheel",
                label="SL: Captain at the Helm",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SL FERRY",
                    summary="Commute window 'Morning office commute': SHIP 80 -> Nybroplan in 14 min (Nacka strand).",
                    details="Captain Sloth at the helm for ferry 80 to Nybroplan in 14 min.",
                    preferred_emotion="captain_wheel",
                    info_line="80 Nybropl 14m,44m",
                    fallback_captions=["Captain Sloth ready! Ferry 80 to Nybroplan in 14m."],
                ),
            ),
            Scenario(
                id="sl_hurry_catch",
                label="SL: Run For Bus/Ferry!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SL BUS",
                    summary="Commute window 'Morning office commute': BUS 443 -> Slussen in 6 min.",
                    details="Next bus leaves in 6 minutes (min walk 5m) - time to head out!",
                    preferred_emotion="hurry_catch",
                    info_line="443 Slussen 6m,14m",
                    fallback_captions=["Grab your coat! Bus 443 to Slussen leaves in 6m."],
                ),
            ),
            Scenario(
                id="sl_metro_conductor",
                label="SL: Metro Conductor",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SL METRO",
                    summary="Commute window 'Evening commute': METRO 14 -> Morby C in 9 min.",
                    details="Green/Red line metro departures.",
                    preferred_emotion="metro_conductor",
                    info_line="14 Morby C 9m,14m",
                    fallback_captions=["Next train! Metro 14 to Morby C in 9m, then 14m."],
                ),
            ),
        ]
