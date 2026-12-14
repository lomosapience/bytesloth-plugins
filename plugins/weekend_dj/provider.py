"""Weekend DJ & TGIF plugin (Priority 50)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.plugin_base import BasePlugin, PluginContext, Scenario


class Plugin(BasePlugin):
    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        wd = now.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
        fri_start = int(settings.get("friday_start_hour", 17))
        include_weekends = bool(settings.get("include_weekends", True))

        if wd == 4 and now.hour >= fri_start:
            return PluginContext(
                badge="TGIF DJ",
                summary="Friday evening! Sprint is over, dropping beats instead of deploys.",
                details="Friday after hours — headphones on, Slack snoozed until Monday.",
                preferred_emotion="tgif_party",
                fallback_captions=[
                    "TGIF! Dropping lo-fi beats, strictly zero Friday deploys.",
                    "Sprint complete! Laptop shut, DJ sloth taking the decks.",
                ],
            )

        if include_weekends and wd in (5, 6):
            if wd == 5 and now.hour >= 19:
                emotion = "dj_scratch"
                badge = "SAT NIGHT"
            elif wd == 6 and now.hour < 14:
                emotion = "weekend_chill"
                badge = "SUN CHILL"
            else:
                emotion = "vibing"
                badge = "WEEKEND"

            return PluginContext(
                badge=badge,
                summary=f"Laid-back {now.strftime('%A')} DJ session.",
                details="No standups, no tickets — just good music and slow vibes.",
                preferred_emotion=emotion,
                fallback_captions=[
                    "Weekend mode: spinning vinyl, ignoring all work notifications.",
                    "Zero standups detected. Maximum chill engaged.",
                    "DJ ByteSloth on the decks. See you Monday, Jira.",
                ],
            )

        return None

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="tgif_party",
                label="Simulate TGIF Party",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="TGIF DJ",
                    summary="Friday 17:00! Sprint closed, headphones on!",
                    details="Pure TGIF joy — zero deployments allowed.",
                    preferred_emotion="tgif_party",
                    fallback_captions=[
                        "TGIF! Dropping beats, strictly zero Friday deploys.",
                    ],
                ),
            ),
            Scenario(
                id="weekend_dj_scratch",
                label="Simulate Weekend DJ",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="DJ SET",
                    summary="Saturday night vinyl scratch set at the desk!",
                    details="Spinning lo-fi house while the Raspberry Pi chills.",
                    preferred_emotion="dj_scratch",
                    fallback_captions=[
                        "DJ ByteSloth live on the decks. Slack stays muted!",
                    ],
                ),
            ),
        ]
