"""Swedish Fika & Nordic Winter plugin (Priority 45)."""

from __future__ import annotations

import logging
from datetime import datetime, time
from typing import Any

import httpx

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

logger = logging.getLogger(__name__)


def _in_window(now_t: time, window_str: str) -> bool:
    if "-" not in window_str:
        return False
    start_s, _, end_s = window_str.partition("-")
    try:
        sh, sm = (int(x) for x in start_s.strip().split(":"))
        eh, em = (int(x) for x in end_s.strip().split(":"))
        return time(sh, sm) <= now_t < time(eh, em)
    except ValueError:
        return False


class Plugin(BasePlugin):
    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_t = now.time()
        morning_w = str(settings.get("morning_fika_window", "10:00-10:30"))
        afternoon_w = str(settings.get("afternoon_fika_window", "15:00-15:30"))

        if _in_window(now_t, morning_w) or _in_window(now_t, afternoon_w):
            eating = now.minute >= 15
            return PluginContext(
                badge="FIKA TIME",
                summary="Sacred Swedish fika break in Stockholm!",
                details="Strong bryggkaffe and fresh kanelbulle. Meetings are legally paused.",
                preferred_emotion="fika_eating" if eating else "fika_cozy",
                fallback_captions=[
                    "Fika time! All PR reviews paused for coffee and kanelbulle.",
                    "Step away from Jira. Cinnamon bun velocity is priority one.",
                    "Stockholm rule #1: never skip the 15:00 fika break.",
                ],
            )

        if not settings.get("enable_winter_blues", True):
            return None

        # Check live Open-Meteo for gloomy overcast / sub-zero Stockholm winter conditions
        lat = float(settings.get("latitude", 59.3293))
        lon = float(settings.get("longitude", 18.0686))
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "current": "temperature_2m,weather_code",
                        "timezone": "auto",
                    },
                )
                resp.raise_for_status()
                cur = resp.json().get("current", {})
            temp_c = cur.get("temperature_2m")
            wcode = int(cur.get("weather_code") or 0)
        except Exception as exc:
            logger.debug("swedish_fika weather check skipped: %s", exc)
            return None

        is_winter_month = now.month in (11, 12, 1, 2, 3)
        is_subzero = temp_c is not None and float(temp_c) <= 0.0
        is_gloomy = wcode in (3, 45, 48, 71, 73, 75, 77, 85, 86)

        if is_subzero or (is_winter_month and is_gloomy):
            dark_afternoon = is_winter_month and now.hour >= 15
            return PluginContext(
                badge="WINTER" if is_subzero else "LOW BATT",
                summary=f"Gloomy Nordic winter ({temp_c}C) in Stockholm.",
                details="Sub-zero skies and 3pm sunset. Surviving strictly on fika and Vitamin D.",
                preferred_emotion="low_battery" if dark_afternoon else "winter_blues",
                fallback_captions=[
                    f"{round(float(temp_c))}C and dark at 3pm. Running on fika and Vitamin D.",
                    "Nordic winter battery at 12 percent. Insert cinnamon bun.",
                    "Stockholm sky says overcast. Sloth says extra scarf and coffee.",
                ],
                ambient_data={"temperature_c": round(float(temp_c), 1)} if temp_c is not None else {},
            )

        return None

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="swedish_fika_break",
                label="Simulate Swedish Fika",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="FIKA TIME",
                    summary="15:00 Swedish fika break with coffee and kanelbulle!",
                    details="Fresh cinnamon bun and hot coffee in Stockholm.",
                    preferred_emotion="fika_cozy",
                    fallback_captions=[
                        "Fika time! All PR reviews paused for coffee and kanelbulle.",
                        "Stockholm rule #1: never deploy before cinnamon bun intake.",
                    ],
                ),
            ),
            Scenario(
                id="nordic_winter_blues",
                label="Simulate Winter Blues",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="WINTER",
                    summary="Dark -3C Stockholm winter afternoon (low battery).",
                    details="Sunset was at 14:52. Wrapped in thick wool scarf.",
                    preferred_emotion="winter_blues",
                    fallback_captions=[
                        "-3C and sunset at 14:52. Surviving on fika and Vitamin D.",
                    ],
                    ambient_data={
                        "city": "Stockholm",
                        "temperature_c": -3.0,
                        "weather_condition": "Overcast Snow",
                    },
                ),
            ),
        ]
