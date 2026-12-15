"""Scheduled one-time Calendar & Appointments plugin with staged reminders and auto-expiry."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

GENERIC_STARTER_SPRITES = {"reminder", "hurry", "focus", "travel"}


def _parse_event_datetime(item: dict[str, Any], tzinfo: Any) -> datetime | None:
    date_str = str(item.get("date") or "").strip()
    time_str = str(item.get("time") or "09:00").strip()
    if len(date_str) != 10:
        return None
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        return dt.replace(tzinfo=tzinfo) if tzinfo is not None else dt
    except ValueError:
        return None


class Plugin(BasePlugin):
    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        raw_events = settings.get("events") or []
        if not isinstance(raw_events, list) or not raw_events:
            return None

        lead_mins = max(15.0, float(settings.get("lead_hours", 2)) * 60.0)
        duration_mins = max(10.0, float(settings.get("duration_minutes", 60)))
        morning_preview = bool(settings.get("morning_preview_enabled", True))

        candidates: list[tuple[float, dict[str, Any], datetime]] = []
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            ev_dt = _parse_event_datetime(item, now.tzinfo)
            if ev_dt is None:
                continue
            mins_until = (ev_dt - now).total_seconds() / 60.0
            # Skip already expired events
            if mins_until < -duration_mins:
                continue
            candidates.append((mins_until, item, ev_dt))

        if not candidates:
            return None

        # Prioritize the soonest upcoming or currently active appointment
        candidates.sort(key=lambda tup: abs(tup[0]))

        for mins_until, item, ev_dt in candidates:
            desc = str(item.get("description") or "Scheduled appointment").strip()
            hhmm = ev_dt.strftime("%H:%M")
            ev_id = str(item.get("id") or f"{ev_dt.strftime('%Y%m%d_%H%M')}")
            saved_emotion = str(item.get("emotion") or "").strip()
            valid_saved = saved_emotion if saved_emotion in self.manifest.sprites else ""
            has_bespoke_sprite = bool(valid_saved and valid_saved not in GENERIC_STARTER_SPRITES)
            saved_badge = str(item.get("badge") or "").strip()[:12].upper()

            # 1. Active appointment window (0 to +duration_minutes)
            if -duration_mins <= mins_until <= 0:
                elapsed = max(0, int(round(-mins_until)))
                emotion = valid_saved or "focus"
                return PluginContext(
                    badge=saved_badge or "IN EVENT",
                    summary=f"Appointment underway ({hhmm}): {desc}",
                    details=f"Scheduled for {ev_dt.strftime('%Y-%m-%d %H:%M')} ({elapsed}m elapsed). Wishing you a smooth appointment.",
                    preferred_emotion=emotion,
                    fallback_captions=[
                        f"Now ({hhmm}): {desc[:48]}!",
                        f"Hope {desc[:36]} is going smoothly!",
                    ],
                    event_signature=f"cal:{ev_id}:active",
                    live_poll_seconds=180,
                    info_line=f"NOW: {desc[:17]}",
                )

            # 2. Urgent final 30 minutes ("grab your keys and go!")
            if 0 < mins_until <= 30:
                m_left = max(1, int(round(mins_until)))
                emotion = valid_saved if has_bespoke_sprite else "hurry"
                return PluginContext(
                    badge=f"SOON {hhmm}",
                    summary=f"Time to head out! {desc} starts in {m_left} min ({hhmm})!",
                    details=f"Scheduled for {ev_dt.strftime('%Y-%m-%d %H:%M')}. Grab keys, jacket, and anything you need.",
                    preferred_emotion=emotion,
                    fallback_captions=[
                        f"In {m_left}m ({hhmm}): {desc[:42]}! Time to go!",
                        f"Grab your keys! {desc[:34]} at {hhmm}!",
                    ],
                    event_signature=f"cal:{ev_id}:hurry",
                    live_poll_seconds=60,
                    info_line=f"IN {m_left}m: {desc[:13]}",
                )

            # 3. Lead-time reminder window (30m to lead_hours)
            if 30 < mins_until <= lead_mins:
                m_left = int(round(mins_until))
                emotion = valid_saved or "reminder"
                return PluginContext(
                    badge=saved_badge or f"AT {hhmm}",
                    summary=f"Upcoming appointment in ~{m_left} min ({hhmm}): {desc}",
                    details=f"Scheduled for {ev_dt.strftime('%Y-%m-%d %H:%M')}. Gentle reminder so it does not sneak up on you.",
                    preferred_emotion=emotion,
                    fallback_captions=[
                        f"Reminder ({hhmm}): {desc[:46]}",
                        f"Heads up! {desc[:38]} coming up at {hhmm}.",
                    ],
                    event_signature=f"cal:{ev_id}:lead",
                    live_poll_seconds=300,
                    info_line=f"{hhmm} {desc[:16]}",
                )

            # 4. Morning-of heads-up (08:00-09:00 local) for appointments later today
            if (
                morning_preview
                and ev_dt.date() == now.date()
                and 8 <= now.hour < 9
                and mins_until > lead_mins
            ):
                emotion = valid_saved or "reminder"
                return PluginContext(
                    badge=f"TODAY {hhmm}",
                    summary=f"Today on your calendar at {hhmm}: {desc}",
                    details=f"Morning heads-up for {ev_dt.strftime('%Y-%m-%d %H:%M')}: {desc}.",
                    preferred_emotion=emotion,
                    fallback_captions=[
                        f"On today's calendar at {hhmm}: {desc[:38]}",
                    ],
                    event_signature=f"cal:{ev_id}:morning",
                    live_poll_seconds=300,
                    info_line=f"{hhmm} {desc[:16]}",
                )

        return None

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="cal_reminder_vet",
                label="Calendar: Vet Reminder",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="VET 13:00",
                    summary="Upcoming appointment in ~90 min (13:00): Vet appointment for our dog.",
                    details="Gentle 2-hour heads-up before heading to the vet.",
                    preferred_emotion="reminder",
                    fallback_captions=[
                        "Reminder (13:00): Vet appointment for the dog! Pack treats.",
                    ],
                    event_signature="sim:cal:vet_reminder",
                    info_line="13:00 Vet appointment",
                ),
            ),
            Scenario(
                id="cal_hurry_leave",
                label="Calendar: Time to Leave",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SOON 13:00",
                    summary="Time to head out! Vet appointment starts in 15 min (13:00)!",
                    details="Grab keys, leash, and head out the door.",
                    preferred_emotion="hurry",
                    fallback_captions=[
                        "15 min to Vet appointment! Grab keys and leash!",
                    ],
                    event_signature="sim:cal:hurry",
                    info_line="IN 15m: Vet appt",
                ),
            ),
            Scenario(
                id="cal_focus_meeting",
                label="Calendar: In Appointment",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="IN EVENT",
                    summary="Appointment underway (14:00): Dentist checkup.",
                    details="Checklist ready, staying calm and organized.",
                    preferred_emotion="focus",
                    fallback_captions=[
                        "Now (14:00): Dentist checkup. Say ah and survive.",
                    ],
                    event_signature="sim:cal:focus",
                    info_line="NOW: Dentist checkup",
                ),
            ),
            Scenario(
                id="cal_travel_trip",
                label="Calendar: Travel Day",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="TRIP 10:30",
                    summary="Upcoming travel (10:30): Flight to Rome from Arlanda.",
                    details="Passport, boarding pass, and travel pillow packed.",
                    preferred_emotion="travel",
                    fallback_captions=[
                        "Flight to Rome at 10:30! Boarding pass & coffee ready.",
                    ],
                    event_signature="sim:cal:travel",
                    info_line="10:30 Flight to Rome",
                ),
            ),
        ]
