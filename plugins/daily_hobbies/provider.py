"""Sloth Fitness & Fun plugin v1.0.0 (Priority 30 — anti-boredom daily hobby rotation)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.plugin_base import BasePlugin, PluginContext, Scenario


def _slot_index(now: datetime) -> int:
    return now.timetuple().tm_yday * 96 + now.hour * 4 + (now.minute // 15)


class Plugin(BasePlugin):
    def _build_activity_context(self, activity: str, now: datetime) -> PluginContext:
        is_post_fika = (10 <= now.hour <= 12) or (15 <= now.hour <= 18)

        if activity == "workout_gym":
            if is_post_fika:
                return PluginContext(
                    badge="GYM TIME",
                    summary="Post-fika dumbbell workout to burn off 4 kanelbullar!",
                    details=(
                        "Ate too many cinnamon buns at fika, so Sloth put on his sweatband and "
                        "started lifting tiny dumbbells in dramatic slow motion."
                    ),
                    preferred_emotion="workout_gym",
                    fallback_captions=[
                        "Ate 4 kanelbullar. Time to lift tiny weights very slowly.",
                        "Burning off cinnamon bun calories at 0.2 reps per minute.",
                        "Sweatband on! One bicep curl per fika pastry eaten today.",
                    ],
                    stat_deltas={"fitness": 7, "restfulness": -7, "stress": -6, "morale": 5, "satiety": -5, "discipline": 1},
                )
            return PluginContext(
                badge="GYM TIME",
                summary="Sloth fitness session lifting dumbbells with athletic sweatband!",
                details="Breaking up screen time with slow-motion strength training.",
                preferred_emotion="workout_gym",
                fallback_captions=[
                    "No skipping arm day! Slowest dumbbell reps in Stockholm.",
                    "Sweatband deployed. Lifting heavy thoughts and light weights.",
                    "Cardio is temporary, sloth strength is forever.",
                ],
                stat_deltas={"fitness": 7, "restfulness": -7, "stress": -6, "morale": 4, "satiety": -4, "discipline": 1},
            )

        if activity == "yoga_stretch":
            return PluginContext(
                badge="SLOTH YOGA",
                summary="Zen desk stretch and slow-motion sloth yoga break!",
                details="Un-shrimping posture after staring at terminals. Deep breaths and big stretches.",
                preferred_emotion="yoga_stretch",
                fallback_captions=[
                    "Sloth yoga: holding one single stretch for 45 minutes.",
                    "Posture check! Un-shrimping my spine before the next bug.",
                    "Inhale espresso, exhale merge conflicts. Zen mode active.",
                ],
                stat_deltas={"fitness": 4, "restfulness": 5, "stress": -9, "morale": 4, "focus": 3, "discipline": 1},
            )

        if activity == "console_gaming":
            return PluginContext(
                badge="GAME ON",
                summary="Console gaming session — gripping the controller for a fun break!",
                details=(
                    "Taking a break from routine to play console games (racing, boss fights, "
                    "or cozy RPGs). High enthusiasm, questionable reflexes."
                ),
                preferred_emotion="console_gaming",
                fallback_captions=[
                    "Just one more boss fight before bed. Famous last words.",
                    "Console warmed up! Sloth reflexes set to hard mode.",
                    "Side quests first, main storyline never. Game on!",
                ],
                stat_deltas={"morale": 7, "stress": -7, "restfulness": -3, "focus": -2, "coziness": 1},
            )

        return PluginContext(
            badge="GUITAR JAM",
            summary="Chill acoustic guitar jam session to shake off boredom!",
            details="Strumming cozy acoustic chords with eyes closed and tiny music notes floating.",
            preferred_emotion="guitar_jam",
            fallback_captions=[
                "Acoustic jam break! Playing the same three chords with soul.",
                "Debugging paused for a tiny living-room guitar concert.",
                "Strumming cozy riffs. Encore costs one cinnamon bun.",
            ],
            stat_deltas={"morale": 6, "stress": -8, "curiosity": 1, "coziness": 1},
        )

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        hobby_pct = max(0, min(100, int(float(settings.get("hobby_percent", 55)))))
        if hobby_pct <= 0:
            return None

        enable_fitness = bool(settings.get("enable_fitness", True))
        enable_gaming = bool(settings.get("enable_gaming", True))
        enable_music = bool(settings.get("enable_music", True))

        is_weekend = now.weekday() >= 5
        hour = now.hour
        is_post_fika = (10 <= hour <= 12) or (15 <= hour <= 17)
        is_evening = hour >= 18

        # Build a time-of-day weighted pool so Sloth's routine feels alive and varied
        pool: list[str] = []
        if is_evening or is_weekend:
            if enable_gaming:
                pool.extend(["console_gaming", "console_gaming"])
            if enable_music:
                pool.append("guitar_jam")
            if enable_fitness:
                pool.extend(["workout_gym", "yoga_stretch"])
        elif is_post_fika:
            if enable_fitness:
                pool.extend(["workout_gym", "workout_gym", "yoga_stretch"])
            if enable_gaming:
                pool.append("console_gaming")
            if enable_music:
                pool.append("guitar_jam")
        else:
            if enable_fitness:
                pool.extend(["yoga_stretch", "workout_gym"])
            if enable_music:
                pool.append("guitar_jam")
            if enable_gaming:
                pool.append("console_gaming")

        if not pool:
            return None

        slot = _slot_index(now)
        # Prime multiplier gives natural-feeling spread across 15-minute slots without overlapping fika's 37
        slot_roll = (slot * 53 + 17) % 100
        if slot_roll >= hobby_pct:
            return None

        activity = pool[(slot // 1) % len(pool)]
        return self._build_activity_context(activity, now)

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="hobby_workout",
                label="Hobby: Gym Workout",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="GYM TIME",
                    summary="Post-fika dumbbell workout to burn off 4 kanelbullar!",
                    details="Sweatband on, lifting dumbbells slowly after eating too many cinnamon buns.",
                    preferred_emotion="workout_gym",
                    fallback_captions=[
                        "Ate 4 kanelbullar. Time to lift tiny weights very slowly.",
                    ],
                ),
            ),
            Scenario(
                id="hobby_yoga",
                label="Hobby: Sloth Yoga",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SLOTH YOGA",
                    summary="Zen desk stretch and slow-motion sloth yoga break!",
                    details="Stretching arms overhead with peaceful closed eyes.",
                    preferred_emotion="yoga_stretch",
                    fallback_captions=[
                        "Sloth yoga: holding one single stretch for 45 minutes.",
                    ],
                ),
            ),
            Scenario(
                id="hobby_gaming",
                label="Hobby: Console Game",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="GAME ON",
                    summary="Evening console gaming session with big grin and controller!",
                    details="Battling a tough boss fight on the living room console.",
                    preferred_emotion="console_gaming",
                    fallback_captions=[
                        "Just one more boss fight before bed. Famous last words.",
                    ],
                ),
            ),
            Scenario(
                id="hobby_guitar",
                label="Hobby: Guitar Jam",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="GUITAR JAM",
                    summary="Chill acoustic guitar jam session with floating music notes!",
                    details="Strumming cozy acoustic chords to break up the day.",
                    preferred_emotion="guitar_jam",
                    fallback_captions=[
                        "Acoustic jam break! Playing the same three chords with soul.",
                    ],
                ),
            ),
        ]
