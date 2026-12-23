"""Swedish Fika & Nordic Winter plugin v1.1.0 (Priority 45 — varied moods & shared winter screen time)."""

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


def _window_end(window_str: str, fallback: time) -> time:
    if "-" not in window_str:
        return fallback
    _, _, end_s = window_str.partition("-")
    try:
        eh, em = (int(x) for x in end_s.strip().split(":"))
        return time(eh, em)
    except ValueError:
        return fallback


def _estimated_fika_buns(now_t: time, morning_w: str, afternoon_w: str) -> int:
    """Estimate kanelbullar eaten today so downstream fitness plugins can joke about burning them off."""
    buns = 0
    if now_t >= _window_end(morning_w, time(10, 30)):
        buns += 2
    elif _in_window(now_t, morning_w):
        buns += 1
    if now_t >= _window_end(afternoon_w, time(15, 30)):
        buns += 2
    elif _in_window(now_t, afternoon_w):
        buns += 1
    return buns


def _slot_index(now: datetime) -> int:
    return now.timetuple().tm_yday * 96 + now.hour * 4 + (now.minute // 15)


class Plugin(BasePlugin):
    def _build_fika_context(self, now: datetime, buns_today: int) -> PluginContext:
        rot = now.timetuple().tm_yday + (1 if now.hour >= 14 else 0) + (now.minute // 15)
        mood = ("fika_cozy", "fika_eating", "semla_feast")[rot % 3]
        if mood == "semla_feast":
            return PluginContext(
                badge="SEMLA TIME",
                summary="Sacred Swedish fika break featuring a fluffy semla / cardamom bun!",
                details="Whipped cream on nose, strong bryggkaffe ready, zero work meetings allowed.",
                preferred_emotion="semla_feast",
                fallback_captions=[
                    "Cream on my nose, zero regrets. Stockholm fika supremacy!",
                    "Is it semla season yet? Asking while already holding one.",
                    "Cardamom bun vs kanelbulle debate officially in session.",
                ],
                ambient_data={"fika_buns_today": max(2, buns_today)},
                stat_deltas={
                    "caffeine_need": -14,
                    "satiety": 16,
                    "morale": 8,
                    "stress": -6,
                    "restfulness": 3,
                    "coziness": 1,
                    "nordic_grit": 3,
                },
            )
        if mood == "fika_eating":
            return PluginContext(
                badge="FIKA TIME",
                summary="Mid-bite kanelbulle bliss during Stockholm fika break!",
                details="Cinnamon bun crumbs on the keyboard. PR reviews paused by Swedish law.",
                preferred_emotion="fika_eating",
                fallback_captions=[
                    "Fika time! All PR reviews paused for coffee and kanelbulle.",
                    "Step away from Jira. Cinnamon bun velocity is priority one.",
                    "Four kanelbullar deep. Future Sloth can do the cardio.",
                ],
                ambient_data={"fika_buns_today": max(2, buns_today)},
                stat_deltas={
                    "caffeine_need": -15,
                    "satiety": 14,
                    "morale": 6,
                    "stress": -6,
                    "restfulness": 3,
                    "coziness": 1,
                    "nordic_grit": 3,
                },
            )
        return PluginContext(
            badge="FIKA TIME",
            summary="Sacred Swedish fika break with strong filter coffee and warm buns!",
            details="Fresh bryggkaffe and warm kanelbulle. Meetings are legally paused.",
            preferred_emotion="fika_cozy",
            fallback_captions=[
                "Stockholm rule #1: never skip the fika break.",
                "Pouring strong bryggkaffe. Deployments wait for cinnamon buns.",
                "Cozy fika recharge in progress. Calories do not count in winter.",
            ],
            ambient_data={"fika_buns_today": max(2, buns_today)},
            stat_deltas={
                "caffeine_need": -16,
                "satiety": 10,
                "morale": 6,
                "stress": -6,
                "restfulness": 4,
                "coziness": 1,
                "nordic_grit": 4,
            },
        )

    def _build_winter_context(
        self,
        now: datetime,
        *,
        temp_c: float | None,
        is_subzero: bool,
        is_snow: bool,
        buns_today: int,
    ) -> PluginContext:
        slot = _slot_index(now)
        temp_str = f"{round(float(temp_c))}C" if temp_c is not None else "chilly"
        ambient: dict[str, Any] = {"fika_buns_today": buns_today}
        if temp_c is not None:
            ambient["temperature_c"] = round(float(temp_c), 1)

        # Pick from time-of-day appropriate Nordic winter moods for high variety
        if now.hour >= 18:
            pool = ("candle_hygge", "glogg_mug", "low_battery")
        elif now.hour >= 15:
            pool = ("candle_hygge", "low_battery", "glogg_mug", "winter_blues")
        elif is_snow or is_subzero:
            pool = ("snow_walk", "winter_blues", "glogg_mug")
        else:
            pool = ("winter_blues", "snow_walk", "candle_hygge")

        chosen = pool[(now.timetuple().tm_yday + slot) % len(pool)]

        if chosen == "candle_hygge":
            return PluginContext(
                badge="NORDIC MYS",
                summary=f"Cozy Stockholm candle hygge ({temp_str} outside) during dark winter hours.",
                details="Lighting a warm winter candle against the Nordic darkness. Peak cozy mys vibes.",
                preferred_emotion="candle_hygge",
                fallback_captions=[
                    f"Dark outside ({temp_str}), candle lit inside. Peak Swedish mys.",
                    "Sun clocked out at 14:50. Switching to candlelight mode.",
                    "Fighting Nordic winter darkness with one tiny brave candle.",
                ],
                ambient_data=ambient,
                stat_deltas={"morale": 4, "stress": -6, "restfulness": 4, "coziness": 1, "nordic_grit": 4},
            )
        if chosen == "glogg_mug":
            return PluginContext(
                badge="GLOGG TIME",
                summary=f"Sipping hot spiced glogg to warm up in {temp_str} Stockholm winter.",
                details="Wrapped in a thick scarf with a steaming mug of Swedish glogg and raisins.",
                preferred_emotion="glogg_mug",
                fallback_captions=[
                    f"{temp_str} in Stockholm. Prescribing myself hot spiced glogg.",
                    "Thick scarf on, steaming glogg in paw. Winter is forgiven.",
                    "Running on hot glogg, cardamom, and stubborn optimism.",
                ],
                ambient_data=ambient,
                stat_deltas={"morale": 5, "satiety": 6, "stress": -5, "caffeine_need": -4, "coziness": 1, "nordic_grit": 5},
            )
        if chosen == "snow_walk":
            return PluginContext(
                badge="SNOW DAY",
                summary=f"Bundled up in a pom-pom beanie watching Nordic winter weather ({temp_str}).",
                details="Crisp Scandinavian cold outside. Wearing maximum wool layers.",
                preferred_emotion="snow_walk",
                fallback_captions=[
                    f"{temp_str} and crisp outside! Pom-pom beanie officially deployed.",
                    "Snowflakes spotted! Sloth walking speed reduced by 40 percent.",
                    "Zero bad weather, only extra-thick Nordic knitwear.",
                ],
                ambient_data=ambient,
                stat_deltas={"fitness": 4, "morale": 3, "restfulness": -2, "caffeine_need": 4, "nordic_grit": 7},
            )
        if chosen == "low_battery":
            return PluginContext(
                badge="LOW BATT",
                summary=f"Nordic winter afternoon slump ({temp_str}) after early 3pm sunset.",
                details="Early Stockholm darkness drained solar power. Needs coffee or Vitamin D.",
                preferred_emotion="low_battery",
                fallback_captions=[
                    f"{temp_str} and dark at 3pm. Running on fika and Vitamin D.",
                    "Nordic winter battery at 12 percent. Insert cinnamon bun.",
                    "Solar panels offline until April. Switching to coffee power.",
                ],
                ambient_data=ambient,
                stat_deltas={"morale": -3, "restfulness": -2, "caffeine_need": 4, "coziness": 1, "nordic_grit": 5},
            )
        return PluginContext(
            badge="WINTER",
            summary=f"Chilly Nordic winter skies ({temp_str}) in Stockholm.",
            details="Overcast Scandinavian winter air. Wrapped tight in a wool scarf.",
            preferred_emotion="winter_blues",
            fallback_captions=[
                f"Stockholm sky says {temp_str} overcast. Extra scarf engaged.",
                "Checking weather: still gray. Checking mug: still warm.",
                "Surviving Scandinavian winter one slow blink at a time.",
            ],
            ambient_data=ambient,
            stat_deltas={"morale": -3, "restfulness": -2, "caffeine_need": 4, "coziness": 1, "nordic_grit": 5},
        )

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_t = now.time()
        morning_w = str(settings.get("morning_fika_window", "10:00-10:30"))
        afternoon_w = str(settings.get("afternoon_fika_window", "15:00-15:30"))
        buns_today = _estimated_fika_buns(now_t, morning_w, afternoon_w)

        if _in_window(now_t, morning_w) or _in_window(now_t, afternoon_w):
            return self._build_fika_context(now, buns_today)

        if not settings.get("enable_winter_blues", True):
            return (
                PluginContext(
                    badge="FIKA",
                    summary=f"Fika bun counter today: {buns_today}.",
                    triggers_costume=False,
                    ambient_data={"fika_buns_today": buns_today},
                )
                if buns_today > 0
                else None
            )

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
        is_snow = wcode in (71, 73, 75, 77, 85, 86)
        is_gloomy = wcode in (3, 45, 48, 71, 73, 75, 77, 85, 86)

        if is_subzero or (is_winter_month and is_gloomy):
            freq_pct = max(0, min(100, int(float(settings.get("winter_blues_percent", 35)))))
            slot_roll = (_slot_index(now) * 37) % 100
            if slot_roll < freq_pct:
                return self._build_winter_context(
                    now,
                    temp_c=float(temp_c) if temp_c is not None else None,
                    is_subzero=is_subzero,
                    is_snow=is_snow,
                    buns_today=buns_today,
                )
            # Yield screen to daily_hobbies & core_hoodie while still sharing ambient weather & bun count
            ambient: dict[str, Any] = {"fika_buns_today": buns_today}
            if temp_c is not None:
                ambient["temperature_c"] = round(float(temp_c), 1)
            return PluginContext(
                badge="WINTER",
                summary=f"Nordic winter ambient ({round(float(temp_c))}C)." if temp_c is not None else "Nordic winter ambient.",
                triggers_costume=False,
                ambient_data=ambient,
            )

        return (
            PluginContext(
                badge="FIKA",
                summary=f"Fika bun counter today: {buns_today}.",
                triggers_costume=False,
                ambient_data={"fika_buns_today": buns_today},
            )
            if buns_today > 0
            else None
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="swedish_fika_break",
                label="Fika: Kanelbulle",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="FIKA TIME",
                    summary="15:00 Swedish fika break with coffee and kanelbulle!",
                    details="Fresh cinnamon bun and hot coffee in Stockholm.",
                    preferred_emotion="fika_cozy",
                    fallback_captions=[
                        "Fika time! All PR reviews paused for coffee and kanelbulle.",
                    ],
                    stat_deltas={"caffeine_need": -16, "satiety": 10, "morale": 6, "stress": -6, "restfulness": 4, "coziness": 1, "nordic_grit": 4},
                ),
            ),
            Scenario(
                id="swedish_fika_semla",
                label="Fika: Semla Feast",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SEMLA TIME",
                    summary="Ecstatic Swedish semla cream bun break!",
                    details="Fluffy whipped cream bun with a tiny dot of cream on the nose.",
                    preferred_emotion="semla_feast",
                    fallback_captions=[
                        "Cream on my nose, zero regrets. Stockholm fika supremacy!",
                    ],
                    stat_deltas={"caffeine_need": -14, "satiety": 16, "morale": 8, "stress": -6, "restfulness": 3, "coziness": 1, "nordic_grit": 3},
                ),
            ),
            Scenario(
                id="nordic_candle_hygge",
                label="Winter: Candle Mys",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="NORDIC MYS",
                    summary="Cozy Stockholm evening lighting a winter candle.",
                    details="Dark at 3pm, warm candle lit indoors.",
                    preferred_emotion="candle_hygge",
                    fallback_captions=[
                        "Sun clocked out at 14:50. Switching to candlelight mode.",
                    ],
                    stat_deltas={"morale": 4, "stress": -6, "restfulness": 4, "coziness": 1, "nordic_grit": 4},
                ),
            ),
            Scenario(
                id="nordic_glogg_mug",
                label="Winter: Hot Glogg",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="GLOGG TIME",
                    summary="Sipping hot spiced glogg in -3C Stockholm winter.",
                    details="Thick scarf and steaming mug of Swedish glogg.",
                    preferred_emotion="glogg_mug",
                    fallback_captions=[
                        "-3C in Stockholm. Prescribing myself hot spiced glogg.",
                    ],
                    stat_deltas={"morale": 5, "satiety": 6, "stress": -5, "caffeine_need": -4, "coziness": 1, "nordic_grit": 5},
                ),
            ),
            Scenario(
                id="nordic_snow_walk",
                label="Winter: Snow Beanie",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SNOW DAY",
                    summary="Bundled up in a pom-pom beanie watching Stockholm snow.",
                    details="Crisp -2C snowflakes outside.",
                    preferred_emotion="snow_walk",
                    fallback_captions=[
                        "Snowflakes spotted! Sloth walking speed reduced by 40 percent.",
                    ],
                    stat_deltas={"fitness": 4, "morale": 3, "restfulness": -2, "caffeine_need": 4, "nordic_grit": 7},
                ),
            ),
        ]
