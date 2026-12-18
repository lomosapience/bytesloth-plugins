"""Solar Flare & Aurora Watch plugin — live NOAA SWPC space weather monitor.

Polls keyless public NOAA SWPC JSON feeds:
- Planetary K-index (`noaa-planetary-k-index.json`) for geomagnetic storms (G1-G5)
  and high-latitude Stockholm aurora potential.
- Live space weather alerts (`alerts.json`) for M-class and X-class solar flares.

Deduplicates solar flare alerts persistently by alert ID/timestamp in
`solar_flare_state.json`, caches readings in memory, and degrades cleanly offline.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

NOAA_KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
NOAA_ALERTS_URL = "https://services.swpc.noaa.gov/products/alerts.json"
HTTP_TIMEOUT = 6.0
MAX_SEEN_ALERTS = 60

FLARE_CODE_RE = re.compile(r"\b([XMCB]\d+(?:\.\d+)?)\b")
FLARE_CONTEXT_RE = re.compile(r"(x-?ray|flare|radio\s+blackout|r[1-5]\s*\(|goes)", re.IGNORECASE)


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


def kp_to_g_scale(kp: float) -> str:
    """Map numeric planetary Kp index to NOAA G-scale label."""
    if kp >= 9.0:
        return "G5"
    if kp >= 8.0:
        return "G4"
    if kp >= 7.0:
        return "G3"
    if kp >= 6.0:
        return "G2"
    if kp >= 5.0:
        return "G1"
    return "G0"


def aurora_hint_for_kp(kp: float) -> str:
    """Return a concise Stockholm/high-latitude aurora hint based on Kp."""
    if kp >= 7.0:
        return "Major aurora storm! Step outside and look up in Stockholm!"
    if kp >= 6.0:
        return "Strong aurora likely visible over Stockholm tonight!"
    if kp >= 5.0:
        return "G1 storm: aurora possible on Stockholm's northern horizon!"
    return "Geomagnetic field quiet."


def parse_kp_index(raw: Any) -> dict[str, Any] | None:
    """Parse NOAA `noaa-planetary-k-index.json` (array-of-arrays or list-of-dicts)."""
    if not isinstance(raw, list) or not raw:
        return None

    # Format A: [["time_tag", "Kp", "a_running", "station_count"], ["2026-12-17 12:00:00.000", "5.33", ...]]
    if isinstance(raw[0], list):
        header = [str(c).strip().lower() for c in raw[0]]
        time_idx = header.index("time_tag") if "time_tag" in header else 0
        kp_idx = header.index("kp") if "kp" in header else (1 if len(header) > 1 else -1)
        if kp_idx < 0:
            return None
        for row in reversed(raw[1:]):
            if not isinstance(row, list) or len(row) <= max(time_idx, kp_idx):
                continue
            try:
                kp_val = float(row[kp_idx])
            except (TypeError, ValueError):
                continue
            return {
                "kp": round(kp_val, 2),
                "g_scale": kp_to_g_scale(kp_val),
                "time_tag": str(row[time_idx]).strip(),
            }
        return None

    # Format B: [{"time_tag": "...", "kp_index": 5.33}, ...]
    for item in reversed(raw):
        if not isinstance(item, dict):
            continue
        raw_kp = item.get("Kp") if item.get("Kp") is not None else item.get("kp_index")
        if raw_kp is None:
            raw_kp = item.get("kp")
        if raw_kp is None:
            continue
        try:
            kp_val = float(raw_kp)
        except (TypeError, ValueError):
            continue
        return {
            "kp": round(kp_val, 2),
            "g_scale": kp_to_g_scale(kp_val),
            "time_tag": str(item.get("time_tag") or "").strip(),
        }
    return None


def parse_solar_alerts(
    raw: Any,
    flare_classes: list[str] | set[str],
    max_age_hours: float = 12.0,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Extract matching solar flare alerts (e.g. M/X class) from NOAA `alerts.json`."""
    if not isinstance(raw, list):
        return []
    allowed = {str(c).strip().upper()[:1] for c in flare_classes if str(c).strip()}
    if not allowed:
        return []

    now = _to_utc(now_utc)
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()

    for entry in raw[:80]:
        if not isinstance(entry, dict):
            continue
        product_id = str(entry.get("product_id") or "").strip()
        issue_dt_str = str(entry.get("issue_datetime") or entry.get("time_tag") or "").strip()
        message = str(entry.get("message") or "").strip()

        # Support xray-flares-latest.json style entries too (`max_class: "M4.2"`)
        direct_class = str(entry.get("max_class") or entry.get("current_class") or "").strip().upper()
        flare_code = ""
        if direct_class and FLARE_CODE_RE.fullmatch(direct_class):
            flare_code = direct_class
        else:
            if not FLARE_CONTEXT_RE.search(message) and not product_id.upper().startswith(("ALT", "SUM", "WAR")):
                continue
            # Look specifically for X-ray flare class tokens like M5.2 or X1.4
            matches = FLARE_CODE_RE.findall(message)
            for tok in matches:
                if tok[0] in allowed:
                    flare_code = tok
                    break
            # Also handle NOAA alerts that mention "X-ray Flux exceeded M5" without decimal
            if not flare_code:
                m_exceed = re.search(r"exceeded\s+([XMCB]\d+(?:\.\d+)?)", message, re.IGNORECASE)
                if m_exceed and m_exceed.group(1)[0].upper() in allowed:
                    flare_code = m_exceed.group(1).upper()

        if not flare_code or flare_code[0] not in allowed:
            continue

        # Check age if timestamp is parseable
        if issue_dt_str:
            norm_ts = issue_dt_str.replace(" ", "T")
            dt = _parse_iso(norm_ts)
            if dt is not None and (now - dt).total_seconds() > max_age_hours * 3600.0:
                continue

        alert_id = f"{product_id or 'SWPC'}:{issue_dt_str or 'ts'}:{flare_code}"
        if alert_id in seen:
            continue
        seen.add(alert_id)
        parsed.append(
            {
                "id": alert_id,
                "product_id": product_id or "SWPC",
                "issue_datetime": issue_dt_str,
                "flare_class": flare_code[0],
                "flare_code": flare_code,
                "summary": sanitize_caption(
                    f"NOAA {flare_code} solar flare alert ({product_id or 'SWPC'})",
                    max_length=120,
                ),
            }
        )

    return parsed


class Plugin(BasePlugin):
    """NOAA SWPC space weather, solar flare, and Stockholm aurora monitor."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._last_poll_at: datetime | None = None
        self._cached_kp: dict[str, Any] | None = None
        self._cached_alerts: list[dict[str, Any]] = []

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "solar_flare_state.json"
        return self.plugin_dir.parent.parent / "data" / "solar_flare_state.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 1,
            "seen_alert_ids": [],
            "last_kp_alert_at": None,
            "active_event": None,
            "last_kp": None,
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
            logger.warning("Failed to read solar_flare state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    async def _fetch_noaa(
        self, flare_classes: list[str], now_utc: datetime
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
        kp_data: dict[str, Any] | None = None
        alerts_data: list[dict[str, Any]] | None = None
        async with httpx.AsyncClient(
            headers={"User-Agent": "ByteSloth-SpaceWeather/1.0"},
            follow_redirects=True,
        ) as client:
            try:
                r_kp = await client.get(NOAA_KP_URL, timeout=HTTP_TIMEOUT)
                r_kp.raise_for_status()
                kp_data = parse_kp_index(r_kp.json())
            except Exception as exc:
                logger.debug("NOAA Kp fetch failed: %s", exc)

            try:
                r_al = await client.get(NOAA_ALERTS_URL, timeout=HTTP_TIMEOUT)
                r_al.raise_for_status()
                alerts_data = parse_solar_alerts(
                    r_al.json(),
                    flare_classes=flare_classes,
                    now_utc=now_utc,
                )
            except Exception as exc:
                logger.debug("NOAA alerts fetch failed: %s", exc)

        return kp_data, alerts_data

    def _build_event_context(
        self,
        event: dict[str, Any],
        now_utc: datetime,
        ambient: dict[str, Any],
    ) -> PluginContext | None:
        if not event:
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        ev_type = event.get("type", "")
        sig = str(event.get("event_signature") or "")

        if ev_type == "solar_flare":
            fcode = str(event.get("flare_code") or "M1.0")
            fclass = str(event.get("flare_class") or fcode[:1]).upper()
            kp_val = event.get("kp")
            kp_part = f" · Kp {kp_val:.1f}" if isinstance(kp_val, (int, float)) else ""
            emotion = "radiation_alert" if fclass == "X" else "tinfoil_hat"
            badge = f"{fclass}-FLARE"
            info = sanitize_caption(f"FLARE {fcode}{kp_part}", max_length=22)
            return PluginContext(
                badge=badge,
                summary=f"NOAA detected a {fcode}-class solar flare! Space weather alert active.",
                details=(
                    f"New NOAA SWPC solar flare alert: class {fcode}"
                    f"{f' (current planetary Kp {kp_val:.1f})' if isinstance(kp_val, (int, float)) else ''}. "
                    "Deliver a witty cyber-sloth space weather quip (tinfoil hat / radio static / aurora incoming)."
                ),
                preferred_emotion=emotion,
                info_line=info,
                event_signature=sig,
                ambient_data=ambient,
                fallback_captions=[
                    f"Solar flare {fcode} detected! Tinfoil hat engaged.",
                    f"Sun just sneezed an {fcode} flare! Guard the Wi-Fi.",
                    f"NOAA alert: {fcode} solar flare incoming!",
                ],
                stat_deltas={"curiosity": 2, "stress": 5, "morale": 2},
            )

        if ev_type == "geomagnetic_storm":
            kp_val = float(event.get("kp", 5.0))
            g_scale = str(event.get("g_scale") or kp_to_g_scale(kp_val))
            hint = aurora_hint_for_kp(kp_val)
            emotion = "aurora_watch" if kp_val >= 5.0 else "tinfoil_hat"
            badge = f"AURORA {g_scale}" if kp_val >= 5.0 else f"KP {kp_val:.1f}"
            info = sanitize_caption(f"Kp {kp_val:.1f} {g_scale} AURORA", max_length=22)
            return PluginContext(
                badge=badge,
                summary=f"Geomagnetic storm Kp {kp_val:.1f} ({g_scale})! {hint}",
                details=(
                    f"NOAA planetary Kp index reached {kp_val:.1f} ({g_scale}). {hint} "
                    "Excite the user about possible Northern Lights in Stockholm in <= 70 ASCII chars."
                ),
                preferred_emotion=emotion,
                info_line=info,
                event_signature=sig,
                ambient_data=ambient,
                fallback_captions=[
                    f"Kp {kp_val:.1f} ({g_scale}) storm! Watch for Stockholm aurora!",
                    f"Geomagnetic storm {g_scale} (Kp {kp_val:.1f})! Eyes on the sky.",
                    f"Solar wind hitting hard: Kp {kp_val:.1f}, aurora watch!",
                ],
                stat_deltas={"curiosity": 3, "morale": 7, "stress": -4},
            )

        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        kp_threshold = float(settings.get("kp_threshold", 5.0))
        raw_classes = settings.get("flare_classes")
        if isinstance(raw_classes, str):
            flare_classes = [c.strip().upper() for c in raw_classes.split(",") if c.strip()]
        elif isinstance(raw_classes, list):
            flare_classes = [str(c).strip().upper() for c in raw_classes if str(c).strip()]
        else:
            flare_classes = ["M", "X"]

        poll_interval_sec = max(60, int(settings.get("poll_interval_sec", 900)))
        cooldown_min = max(10.0, float(settings.get("cooldown_min", 60)))
        display_min = max(3.0, float(settings.get("event_display_minutes", 15)))

        state = self._load_state(settings)

        kp_data = self._cached_kp
        alerts_data: list[dict[str, Any]] | None = self._cached_alerts
        should_poll = (
            self._last_poll_at is None
            or (now_utc - self._last_poll_at).total_seconds() >= poll_interval_sec
        )
        if should_poll:
            fresh_kp, fresh_alerts = await self._fetch_noaa(flare_classes, now_utc)
            if fresh_kp is not None or fresh_alerts is not None:
                self._last_poll_at = now_utc
            if fresh_kp is not None:
                kp_data = fresh_kp
                self._cached_kp = fresh_kp
            if fresh_alerts is not None:
                alerts_data = fresh_alerts
                self._cached_alerts = fresh_alerts

        ambient: dict[str, Any] = {}
        current_kp: float | None = None
        if kp_data is not None:
            current_kp = float(kp_data["kp"])
            ambient["solar_kp"] = current_kp
            ambient["solar_g_scale"] = kp_data["g_scale"]

        # Check for new unseen M/X solar flare alerts (highest priority)
        seen_ids: list[str] = list(state.get("seen_alert_ids") or [])
        seen_set = set(seen_ids)
        new_flares = [a for a in (alerts_data or []) if a["id"] not in seen_set]
        state_dirty = False

        if new_flares:
            # Prefer X-class over M-class if multiple arrived together
            new_flares.sort(key=lambda a: (0 if a["flare_class"] == "X" else 1, a["id"]))
            top_flare = new_flares[0]
            for a in new_flares:
                seen_ids.append(a["id"])
            state["seen_alert_ids"] = seen_ids[-MAX_SEEN_ALERTS:]
            state["active_event"] = {
                "type": "solar_flare",
                "alert_id": top_flare["id"],
                "flare_class": top_flare["flare_class"],
                "flare_code": top_flare["flare_code"],
                "kp": current_kp,
                "created_at": now_utc.isoformat(),
                "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                "event_signature": f"solar:flare:{top_flare['id']}",
            }
            state_dirty = True
        elif current_kp is not None and current_kp >= kp_threshold:
            last_kp_dt = _parse_iso(state.get("last_kp_alert_at"))
            cooldown_ok = (
                last_kp_dt is None
                or (now_utc - last_kp_dt).total_seconds() >= cooldown_min * 60.0
            )
            if cooldown_ok:
                state["last_kp_alert_at"] = now_utc.isoformat()
                state["active_event"] = {
                    "type": "geomagnetic_storm",
                    "kp": current_kp,
                    "g_scale": kp_data["g_scale"],
                    "created_at": now_utc.isoformat(),
                    "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                    "event_signature": f"solar:kp:{kp_data['g_scale']}:{now_utc.strftime('%Y%m%d%H')}",
                }
                state_dirty = True

        if kp_data is not None and state.get("last_kp") != kp_data:
            state["last_kp"] = kp_data
            state_dirty = True

        if state_dirty:
            self._save_state(state, settings)

        ev_ctx = self._build_event_context(state.get("active_event") or {}, now_utc, ambient)
        if ev_ctx is not None:
            return ev_ctx

        if kp_data is None:
            # Offline with no cached reading or active alert -> dormant cleanly
            return None

        # Calm space weather -> ambient only
        return PluginContext(
            badge="SOLAR",
            summary=f"Space weather calm: planetary Kp {kp_data['kp']:.1f} ({kp_data['g_scale']}).",
            details="",
            preferred_emotion="solar_calm",
            triggers_costume=False,
            ambient_data=ambient,
            fallback_captions=[f"Sun is chill today: Kp {kp_data['kp']:.1f}."],
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="solar_aurora_g2",
                label="Solar: Aurora Storm (G2)",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="AURORA G2",
                    summary="Geomagnetic storm Kp 6.3 (G2)! Strong aurora likely visible over Stockholm tonight!",
                    details="NOAA planetary Kp index reached 6.3 (G2). Northern Lights watch!",
                    preferred_emotion="aurora_watch",
                    info_line="Kp 6.3 G2 AURORA",
                    fallback_captions=["Kp 6.3 (G2) storm! Watch for Stockholm aurora!"],
                ),
            ),
            Scenario(
                id="solar_m_flare",
                label="Solar: M-Class Flare",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="M-FLARE",
                    summary="NOAA detected an M4.8-class solar flare! Space weather alert active.",
                    details="New NOAA SWPC M4.8 solar flare alert.",
                    preferred_emotion="tinfoil_hat",
                    info_line="FLARE M4.8 · Kp 3.3",
                    fallback_captions=["Solar flare M4.8 detected! Tinfoil hat engaged."],
                ),
            ),
            Scenario(
                id="solar_x_flare",
                label="Solar: X-Class Flare!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="X-FLARE",
                    summary="NOAA detected an X1.9-class solar flare! Major solar radio event.",
                    details="Major X-class solar flare reported by NOAA SWPC.",
                    preferred_emotion="radiation_alert",
                    info_line="FLARE X1.9 · Kp 5.7",
                    fallback_captions=["Major X1.9 solar flare! Shield the Raspberry Pi!"],
                ),
            ),
        ]
