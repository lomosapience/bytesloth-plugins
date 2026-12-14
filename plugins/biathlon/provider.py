"""Biathlon World Cup plugin powered by live RFC 5545 .ics calendar feed + real-time race phases."""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

logger = logging.getLogger("bytesloth.plugin.biathlon")

DEFAULT_ICAL_URL = (
    "https://calendar.google.com/calendar/ical/"
    "24b576eea5daae8baf3311adf137e654123ae1e206a50c9748ca1be9c3b31c3e"
    "%40group.calendar.google.com/public/basic.ics"
)


@dataclass
class BiathlonRaceEvent:
    start: datetime
    end: datetime | None
    summary: str
    location: str = ""


def _ascii_clean(text: str) -> str:
    """Normalize accented venue names (e.g. Ostersund, Otepaa) & dashes to clean ASCII."""
    cleaned = (
        text.replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\n", " ")
    )
    cleaned = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_ics_datetime(prop_name: str, value: str) -> datetime | None:
    """Parse RFC 5545 DTSTART/DTEND values (UTC 'Z', TZID=..., or floating)."""
    val = value.strip()
    if "T" not in val:
        # Skip all-day date-only markers; race events carry exact start times
        return None
    if val.endswith("Z"):
        try:
            return datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    tz: Any = timezone.utc
    if "TZID=" in prop_name:
        tzid = prop_name.split("TZID=", 1)[1].split(";", 1)[0].strip()
        try:
            tz = ZoneInfo(tzid)
        except Exception:
            tz = timezone.utc
    try:
        return datetime.strptime(val[:15], "%Y%m%dT%H%M%S").replace(tzinfo=tz)
    except ValueError:
        return None


def parse_ical_events(ics_text: str) -> list[BiathlonRaceEvent]:
    """Pure-Python RFC 5545 VEVENT parser (zero external dependencies for Pi RAM budget)."""
    # Unfold folded RFC 5545 lines (CRLF/LF followed by space or tab)
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text)
    events: list[BiathlonRaceEvent] = []
    in_event = False
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    summary = ""
    location = ""

    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if line == "BEGIN:VEVENT":
            in_event = True
            start_dt = None
            end_dt = None
            summary = ""
            location = ""
            continue
        if line == "END:VEVENT":
            if in_event and start_dt is not None and summary:
                events.append(
                    BiathlonRaceEvent(
                        start=start_dt,
                        end=end_dt,
                        summary=_ascii_clean(summary),
                        location=_ascii_clean(location),
                    )
                )
            in_event = False
            continue
        if not in_event or ":" not in line:
            continue

        prop, _, val = line.partition(":")
        prop_upper = prop.upper()
        if prop_upper.startswith("DTSTART"):
            start_dt = _parse_ics_datetime(prop, val)
        elif prop_upper.startswith("DTEND"):
            end_dt = _parse_ics_datetime(prop, val)
        elif prop_upper == "SUMMARY":
            summary = val
        elif prop_upper == "LOCATION":
            location = val

    events.sort(key=lambda e: e.start)
    return events


def evaluate_race_events(
    events: list[BiathlonRaceEvent], now: datetime
) -> PluginContext | None:
    """Return real-time Pre-Race / Race Start / Live / Finish context for any active race."""
    ref_now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    for ev in events:
        start_local = ev.start.astimezone(ref_now.tzinfo)
        mins = (ref_now - start_local).total_seconds() / 60.0
        if mins < -15 or mins >= 65:
            continue

        loc_suffix = f" ({ev.location})" if ev.location and ev.location.lower() not in ev.summary.lower() else ""
        race_label = f"{ev.summary}{loc_suffix}"
        race_key = re.sub(r"[^a-zA-Z0-9]+", "_", f"{start_local.strftime('%Y%m%d_%H%M')}_{ev.summary[:18]}").strip("_")

        if -15 <= mins < 0:
            mins_left = max(1, int(round(-mins)))
            return PluginContext(
                badge="RACE SOON",
                summary=f"{race_label} starts in {mins_left} min!",
                details=f"Zeroing rifles on the range before {race_label} ({start_local.strftime('%H:%M')} local).",
                preferred_emotion="shooting",
                fallback_captions=[
                    f"{ev.summary[:34]} starts at {start_local.strftime('%H:%M')}! Zeroing rifles.",
                ],
                event_signature=f"biathlon:{race_key}:pre",
                live_poll_seconds=30,
            )

        if 0 <= mins < 10:
            return PluginContext(
                badge="RACE START",
                summary=f"RACE START! {race_label} is underway!",
                details=f"{race_label} just kicked off at {start_local.strftime('%H:%M')}. Clean shooting, fast skis!",
                preferred_emotion="firing",
                fallback_captions=[
                    f"RACE START! {ev.summary[:32]} is live! Zero penalty loops!",
                ],
                event_signature=f"biathlon:{race_key}:start",
                live_poll_seconds=30,
            )

        if 10 <= mins < 45:
            return PluginContext(
                badge="LIVE RACE",
                summary=f"LIVE: {race_label} on the shooting range!",
                details=f"{race_label} in progress ({int(mins)} min elapsed). Hoping for 5/5 clean targets.",
                preferred_emotion="shooting" if int(mins) % 10 < 5 else "firing",
                fallback_captions=[
                    "LIVE Biathlon! Holding breath for five-for-five on the range.",
                ],
                event_signature=f"biathlon:{race_key}:live",
                live_poll_seconds=45,
            )

        # 45 <= mins < 65: Finish & podium window
        return PluginContext(
            badge="RACE FINISH",
            summary=f"RACE FINISH! {race_label} has wrapped up!",
            details=f"Crossing the finish line in {race_label}. Time for warm cocoa.",
            preferred_emotion="victory",
            fallback_captions=[
                "Biathlon finish line! Pouring warm cocoa after the final sprint.",
            ],
            event_signature=f"biathlon:{race_key}:finish",
            live_poll_seconds=120,
        )

    return None


class Plugin(BasePlugin):
    def __init__(self, manifest, plugin_dir) -> None:
        super().__init__(manifest, plugin_dir)
        self._ical_cache: tuple[str, float, list[BiathlonRaceEvent]] | None = None

    def _check_manual_schedule(
        self, now: datetime, schedule: list[Any]
    ) -> PluginContext | None:
        manual_events: list[BiathlonRaceEvent] = []
        for raw in schedule:
            text = str(raw).strip()
            if not text or ":" not in text:
                continue
            parts = text.split(":", 2)
            if len(parts) < 3:
                continue
            dt_str = f"{parts[0]}:{parts[1]}".strip()
            race_name = parts[2].strip() or "Biathlon World Cup"
            try:
                start_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
                if now.tzinfo is not None:
                    start_dt = start_dt.replace(tzinfo=now.tzinfo)
                else:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            manual_events.append(BiathlonRaceEvent(start=start_dt, end=None, summary=race_name))
        return evaluate_race_events(manual_events, now)

    async def _fetch_ical_events(self, ical_url: str) -> list[BiathlonRaceEvent] | None:
        url = ical_url.strip()
        if not url:
            return None
        # Cache .ics schedule for 6 hours (~4 requests/day)
        if (
            self._ical_cache is not None
            and self._ical_cache[0] == url
            and (time.monotonic() - self._ical_cache[1]) < 6 * 3600
        ):
            return self._ical_cache[2]

        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(url)
                resp.raise_for_status()
            events = parse_ical_events(resp.text)
            self._ical_cache = (url, time.monotonic(), events)
            return events
        except Exception as exc:
            logger.warning("Biathlon .ics fetch failed (%s); falling back to stage ranges", exc)
            return None

    def _offline_stage_fallback(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        today = now.date()
        start_h = int(settings.get("race_start_hour", 10))
        end_h = int(settings.get("race_end_hour", 17))
        if not (start_h <= now.hour < end_h):
            return None

        for entry in settings.get("race_ranges") or []:
            text = str(entry).strip()
            if ".." not in text:
                continue
            range_part, _, venue = text.partition(":")
            start_s, _, end_s = range_part.partition("..")
            try:
                start_d = date.fromisoformat(start_s.strip())
                end_d = date.fromisoformat(end_s.strip())
            except ValueError:
                continue
            if start_d <= today <= end_d:
                venue_name = venue.strip() or "World Cup"
                if now.hour >= end_h - 1:
                    pref_em = "victory"
                    phase = "post-race wrap-up"
                    sig_phase = "finish"
                elif now.hour >= start_h + 2:
                    pref_em = "firing"
                    phase = "live race action"
                    sig_phase = "live"
                else:
                    pref_em = "shooting"
                    phase = "pre-race zeroing on the range"
                    sig_phase = "start"

                return PluginContext(
                    badge="BIATHLON",
                    summary=f"Biathlon World Cup in {venue_name} ({phase})!",
                    details=f"Stage: {venue_name}. Hoping for 20/20 clean shooting and zero penalty loops.",
                    preferred_emotion=pref_em,
                    fallback_captions=[
                        f"Biathlon in {venue_name}! Five for five on the range.",
                    ],
                    event_signature=f"biathlon:offline:{today.isoformat()}:{sig_phase}",
                    live_poll_seconds=120,
                )
        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        # 1. Explicit manual exact schedule overrides
        manual = self._check_manual_schedule(now, list(settings.get("race_schedule") or []))
        if manual is not None:
            return manual

        # 2. Live public .ics calendar feed (exact UTC race start/live/finish windows)
        if settings.get("use_live_ical", True):
            ical_url = str(settings.get("ical_url") or DEFAULT_ICAL_URL)
            events = await self._fetch_ical_events(ical_url)
            if events is not None:
                # Feed succeeded -> trust exact race timestamps (stay quiet when no race is live)
                return evaluate_race_events(events, now)

        # 3. Offline fallback stage window (only if live .ics is disabled or unreachable)
        return self._offline_stage_fallback(now, settings)

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="biathlon_race_start",
                label="Simulate Race Start",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="RACE START",
                    summary="RACE START! Ostersund Biathlon Pursuit is underway!",
                    details="Crisp snow, rifles ready, zero tolerance for penalty loops.",
                    preferred_emotion="firing",
                    fallback_captions=[
                        "RACE START in Ostersund! Five for five on the first bout!",
                    ],
                    ambient_data={
                        "city": "Ostersund",
                        "temperature_c": -4.0,
                        "weather_condition": "Snow",
                    },
                    event_signature="sim:biathlon:start",
                ),
            ),
            Scenario(
                id="biathlon_race_finish",
                label="Simulate Race Finish",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="RACE FINISH",
                    summary="RACE FINISH! Clean 20/20 shooting in Ostersund!",
                    details="Podium finish! Pouring hot cocoa after the final sprint.",
                    preferred_emotion="victory",
                    fallback_captions=[
                        "20 out of 20 at the finish line! Pouring warm cocoa now.",
                    ],
                    ambient_data={
                        "city": "Ostersund",
                        "temperature_c": -4.0,
                        "weather_condition": "Snow",
                    },
                    event_signature="sim:biathlon:finish",
                ),
            ),
        ]
