"""Jewish Holidays plugin powered by keyless live Hebcal API (exact sunset times) + offline fallback."""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

logger = logging.getLogger("bytesloth.plugin.jewish_holidays")

HEBCAL_API_URL = "https://www.hebcal.com/hebcal"
_CHANUKAH_CANDLE_RE = re.compile(r"Chanukah:\s*(\d+)\s*Candle", re.IGNORECASE)


def _parse_iso_dt(raw: str, fallback_tz: Any) -> datetime | None:
    if not raw or "T" not in raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None and fallback_tz is not None:
            dt = dt.replace(tzinfo=fallback_tz)
        return dt
    except ValueError:
        return None


def _ensure_comparable(dt: datetime, ref: datetime) -> datetime:
    if ref.tzinfo is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=ref.tzinfo)
    if ref.tzinfo is None and dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    if ref.tzinfo is not None and dt.tzinfo is not None:
        return dt.astimezone(ref.tzinfo)
    return dt


def calculate_hanukkah_night(today: date, starts: list[str]) -> int | None:
    """Offline fallback helper for Hanukkah night 1..8 from Night-1 ISO start dates."""
    for raw in starts:
        try:
            start_d = date.fromisoformat(str(raw).strip())
        except ValueError:
            continue
        delta = (today - start_d).days
        if 0 <= delta <= 7:
            return delta + 1
    return None


def parse_hebcal_context(
    items: list[dict[str, Any]],
    now: datetime,
    *,
    shabbat_enabled: bool = True,
) -> PluginContext | None:
    """Evaluate Hebcal JSON items at `now` for Hanukkah, Passover, and exact-sunset Shabbat."""
    today = now.date()

    # Collect Shabbat windows: Friday candle lighting -> Saturday Havdalah
    friday_candles: list[datetime] = []
    saturday_havdalah: list[datetime] = []
    # Collect Hanukkah candle-lighting timestamps: list[(night_num, start_dt)]
    chanukah_nights: list[tuple[int, datetime]] = []
    chanukah_8th_day_date: date | None = None
    # Collect Passover dates: dict[date, title]
    pesach_days: dict[date, str] = {}

    for item in items:
        cat = str(item.get("category") or "").lower()
        title = str(item.get("title") or "").strip()
        raw_date = str(item.get("date") or "").strip()
        if not raw_date:
            continue

        dt = _parse_iso_dt(raw_date, now.tzinfo)
        if dt is not None:
            dt = _ensure_comparable(dt, now)

        if cat == "candles" and dt is not None and dt.weekday() == 4:
            friday_candles.append(dt)
        elif cat == "havdalah" and dt is not None and dt.weekday() == 5:
            saturday_havdalah.append(dt)

        m = _CHANUKAH_CANDLE_RE.search(title)
        if m and dt is not None:
            night_num = int(m.group(1))
            if 1 <= night_num <= 8:
                chanukah_nights.append((night_num, dt))
        elif "chanukah: 8th day" in title.lower():
            try:
                chanukah_8th_day_date = date.fromisoformat(raw_date[:10])
            except ValueError:
                pass

        if cat == "holiday" and "pesach" in title.lower():
            try:
                pesach_days[date.fromisoformat(raw_date[:10])] = title
            except ValueError:
                pass

    # Determine if exact Shabbat window is active right now
    active_shabbat: tuple[datetime, datetime] | None = None
    if shabbat_enabled:
        for fri_dt in sorted(friday_candles):
            # Match with Saturday Havdalah 1 day later (or fallback +25h)
            matching_hav = [
                h for h in saturday_havdalah if timedelta(hours=18) <= (h - fri_dt) <= timedelta(hours=32)
            ]
            end_dt = matching_hav[0] if matching_hav else (fri_dt + timedelta(hours=25))
            if fri_dt <= now < end_dt:
                active_shabbat = (fri_dt, end_dt)
                break

    # 1. Hanukkah (exact candle night 1..8 transitioning at exact sunset candle-lighting time)
    if chanukah_nights:
        chanukah_nights.sort(key=lambda pair: pair[1])
        active_night: tuple[int, datetime] | None = None
        for idx, (night_num, start_dt) in enumerate(chanukah_nights):
            if idx + 1 < len(chanukah_nights):
                next_dt = chanukah_nights[idx + 1][1]
            elif chanukah_8th_day_date is not None:
                # 8th day concludes around evening (18:00 local if no Havdalah)
                next_dt = datetime(
                    chanukah_8th_day_date.year,
                    chanukah_8th_day_date.month,
                    chanukah_8th_day_date.day,
                    18,
                    0,
                    tzinfo=now.tzinfo,
                )
            else:
                next_dt = start_dt + timedelta(hours=24)

            if start_dt <= now < next_dt:
                active_night = (night_num, start_dt)
                break

        if active_night is not None:
            night_num, lit_dt = active_night
            hours_since_lighting = (now - lit_dt).total_seconds() / 3600.0
            is_lighting_evening = hours_since_lighting < 6.0 or now.hour >= 16
            shabbat_note = (
                f" Also Shabbat Shalom (Havdalah at {active_shabbat[1].strftime('%H:%M')})."
                if active_shabbat is not None
                else ""
            )
            return PluginContext(
                badge=f"HANUKKAH {night_num}/8",
                summary=f"Hanukkah Night {night_num} of 8!",
                details=(
                    f"Candle lighting at {lit_dt.strftime('%H:%M')} local time: "
                    f"{night_num} candle(s) plus the shamash.{shabbat_note}"
                ),
                preferred_emotion="hanukkah_menorah" if is_lighting_evening else "hanukkah_dreidel",
                fallback_captions=[
                    f"Hanukkah Night {night_num} of 8! Menorah lit, bugs postponed.",
                ],
                event_signature=f"hebcal:hanukkah:{night_num}:{'eve' if is_lighting_evening else 'day'}",
                live_poll_seconds=300,
            )

    # 2. Passover (Pesach)
    if today in pesach_days:
        pesach_title = pesach_days[today]
        shabbat_note = (
            f" Shabbat Shalom until {active_shabbat[1].strftime('%H:%M')}."
            if active_shabbat is not None
            else ""
        )
        return PluginContext(
            badge="PASSOVER",
            summary=f"{pesach_title} (Chag Sameach!).",
            details=f"Passover holiday ({pesach_title}). Matzah mode active.{shabbat_note}",
            preferred_emotion="passover_matzah",
            fallback_captions=[
                "Chag Sameach! Fueling tonight's desk shift on matzah.",
            ],
            event_signature=f"hebcal:pesach:{today.isoformat()}",
        )

    # 3. Weekly Shabbat (exact astronomical sunset to Havdalah)
    if active_shabbat is not None:
        fri_dt, hav_dt = active_shabbat
        mins_to_hav = (hav_dt - now).total_seconds() / 60.0
        return PluginContext(
            badge="SHABBAT",
            summary="Shabbat Shalom! Peaceful deploy-free rest.",
            details=(
                f"Exact local Shabbat window: candle lighting {fri_dt.strftime('%H:%M')} "
                f"to Havdalah {hav_dt.strftime('%H:%M')}."
            ),
            preferred_emotion="shabbat_kiddush",
            fallback_captions=[
                "Shabbat Shalom! Closing the laptop, keeping the calm.",
            ],
            event_signature=f"hebcal:shabbat:{fri_dt.date().isoformat()}",
            live_poll_seconds=60 if mins_to_hav <= 45 else 300,
        )

    return None


class Plugin(BasePlugin):
    def __init__(self, manifest, plugin_dir) -> None:
        super().__init__(manifest, plugin_dir)
        self._hebcal_cache: tuple[str, float, list[dict[str, Any]]] | None = None

    async def _fetch_hebcal_items(
        self, now: datetime, settings: dict[str, Any]
    ) -> list[dict[str, Any]] | None:
        lat = float(settings.get("latitude", 59.3293))
        lon = float(settings.get("longitude", 18.0686))
        tzid = str(settings.get("timezone") or "Europe/Stockholm").strip()
        start_d = (now.date() - timedelta(days=3)).isoformat()
        end_d = (now.date() + timedelta(days=10)).isoformat()
        cache_key = f"{lat:.4f}:{lon:.4f}:{tzid}:{start_d}:{end_d}"

        # Cache Hebcal window for 6 hours (~4 tiny calls/day)
        if (
            self._hebcal_cache is not None
            and self._hebcal_cache[0] == cache_key
            and (time.monotonic() - self._hebcal_cache[1]) < 6 * 3600
        ):
            return self._hebcal_cache[2]

        params = {
            "v": "1",
            "cfg": "json",
            "maj": "on",
            "min": "on",
            "c": "on",
            "M": "on",
            "geo": "pos",
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "tzid": tzid,
            "start": start_d,
            "end": end_d,
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(HEBCAL_API_URL, params=params)
                resp.raise_for_status()
                data = resp.json()
            items = list(data.get("items") or [])
            self._hebcal_cache = (cache_key, time.monotonic(), items)
            return items
        except Exception as exc:
            logger.warning("Hebcal live fetch failed (%s); falling back to local dates", exc)
            return None

    def _offline_fallback(self, now: datetime, settings: dict[str, Any]) -> PluginContext | None:
        today = now.date()

        night = calculate_hanukkah_night(today, list(settings.get("hanukkah_starts") or []))
        if night is not None:
            return PluginContext(
                badge=f"HANUKKAH {night}/8",
                summary=f"Hanukkah Night {night} of 8!",
                details=f"Lighting {night} candle(s) plus the shamash tonight.",
                preferred_emotion="hanukkah_menorah" if now.hour >= 16 else "hanukkah_dreidel",
                fallback_captions=[
                    f"Hanukkah Night {night} of 8! Menorah lit, bugs postponed.",
                ],
                event_signature=f"offline:hanukkah:{night}",
            )

        for raw_range in settings.get("passover_ranges") or []:
            text = str(raw_range).strip()
            if ".." not in text:
                continue
            start_s, _, end_s = text.partition("..")
            try:
                start_d = date.fromisoformat(start_s.strip())
                end_d = date.fromisoformat(end_s.strip())
            except ValueError:
                continue
            if start_d <= today <= end_d:
                day_num = (today - start_d).days + 1
                return PluginContext(
                    badge="PASSOVER",
                    summary=f"Passover Day {day_num} (Chag Sameach!).",
                    details="Matzah mode enabled.",
                    preferred_emotion="passover_matzah",
                    fallback_captions=[
                        "Chag Sameach! Fueling tonight's desk shift on matzah.",
                    ],
                    event_signature=f"offline:pesach:{today.isoformat()}",
                )

        if settings.get("shabbat_enabled", True):
            fri_h = int(settings.get("shabbat_friday_start_hour", 17))
            sat_h = int(settings.get("shabbat_saturday_end_hour", 20))
            wd = now.weekday()
            if (wd == 4 and now.hour >= fri_h) or (wd == 5 and now.hour < sat_h):
                return PluginContext(
                    badge="SHABBAT",
                    summary="Shabbat Shalom! Peaceful deploy-free rest.",
                    details="Offline Shabbat schedule active.",
                    preferred_emotion="shabbat_kiddush",
                    fallback_captions=[
                        "Shabbat Shalom! Closing the laptop, keeping the calm.",
                    ],
                    event_signature=f"offline:shabbat:{today.isoformat()}",
                )

        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        tzid = str(settings.get("timezone") or "Europe/Stockholm").strip()
        try:
            local_tz = ZoneInfo(tzid)
            local_now = now.astimezone(local_tz) if now.tzinfo else now.replace(tzinfo=local_tz)
        except Exception:
            local_now = now

        if settings.get("use_live_hebcal", True):
            items = await self._fetch_hebcal_items(local_now, settings)
            if items is not None:
                return parse_hebcal_context(
                    items,
                    local_now,
                    shabbat_enabled=bool(settings.get("shabbat_enabled", True)),
                )

        return self._offline_fallback(local_now, settings)

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="hanukkah_night_5",
                label="Simulate Hanukkah",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="HANUKKAH 5/8",
                    summary="Hanukkah Night 5 of 8!",
                    details="Five candles plus shamash glowing bright; dreidel spinning on the desk.",
                    preferred_emotion="hanukkah_menorah",
                    fallback_captions=[
                        "Hanukkah Night 5 of 8! Menorah lit, prod bugs postponed.",
                    ],
                    event_signature="sim:hanukkah:5",
                ),
            ),
            Scenario(
                id="shabbat_peace",
                label="Simulate Shabbat",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SHABBAT",
                    summary="Shabbat Shalom! Deploy-free peaceful evening.",
                    details="Kiddush cup ready, production frozen until Havdalah.",
                    preferred_emotion="shabbat_kiddush",
                    fallback_captions=[
                        "Shabbat Shalom! Closing the laptop, keeping the calm.",
                    ],
                    event_signature="sim:shabbat",
                ),
            ),
        ]
