"""Homelab & Ops HTTP/TCP healthcheck plugin (Priority 85)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

logger = logging.getLogger(__name__)


async def _probe_target(target: str, timeout_s: float) -> str | None:
    """Return error description if target fails, or None when healthy."""
    t = target.strip()
    if not t:
        return None

    # Support explicit tcp://host:port or bare host:port
    if t.startswith("tcp://") or ("://" not in t and ":" in t):
        parsed = urlparse(t if "://" in t else f"tcp://{t}")
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            return f"Invalid TCP target: {t}"
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout_s
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return None
        except Exception:
            return f"{host}:{port} unreachable"

    # Default HTTP/HTTPS health probe
    url = t if "://" in t else f"http://{t}"
    try:
        async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                return f"{url} (HTTP {resp.status_code})"
        return None
    except Exception:
        return f"{url} timed out"


class Plugin(BasePlugin):
    def __init__(self, manifest, plugin_dir) -> None:
        super().__init__(manifest, plugin_dir)
        self._had_outage = False
        self._failure_streak = 0

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        targets = [str(x).strip() for x in (settings.get("endpoints") or []) if str(x).strip()]
        if not targets:
            # Graceful standby when unconfigured
            return None

        timeout_s = max(1.0, float(settings.get("timeout_seconds", 3)))
        results = await asyncio.gather(*(_probe_target(t, timeout_s) for t in targets))
        failures = [err for err in results if err is not None]

        if failures:
            self._had_outage = True
            self._failure_streak += 1
            emotion = "fixing" if self._failure_streak >= 2 else "alert"
            return PluginContext(
                badge="OPS ALERT",
                summary=f"Homelab alert: {len(failures)}/{len(targets)} target(s) failing!",
                details=f"Down: {', '.join(failures[:3])}",
                preferred_emotion=emotion,
                fallback_captions=[
                    "Homelab alert! Grab the hard hat and tail docker logs.",
                    f"{len(failures)} service(s) down! Furiously smashing mechanical keys.",
                ],
                triggers_costume=True,
                ambient_data={"homelab_down": len(failures), "homelab_total": len(targets)},
                event_signature=f"homelab:down:{len(failures)}:{emotion}",
                live_poll_seconds=45,
            )

        # Transition from outage -> resolved victory state!
        if self._had_outage:
            self._had_outage = False
            self._failure_streak = 0
            return PluginContext(
                badge="RESOLVED",
                summary=f"Homelab recovered! All {len(targets)} targets back online.",
                details="Outage resolved cleanly. Time for victory coffee.",
                preferred_emotion="resolved",
                fallback_captions=[
                    "Incident resolved! All homelab services back in the green.",
                    "Fixed it! Pretending that outage was planned maintenance.",
                ],
                triggers_costume=True,
                ambient_data={"homelab_down": 0, "homelab_total": len(targets)},
                event_signature="homelab:resolved",
                live_poll_seconds=60,
            )

        show_healthy = bool(settings.get("show_monitoring_costume", False))
        return PluginContext(
            badge="OPS GREEN",
            summary=f"All {len(targets)} homelab target(s) healthy.",
            details="Calm hard-hat monitoring with hot coffee.",
            preferred_emotion="monitoring",
            fallback_captions=[
                "All homelab dashboards green. Sipping coffee in peace.",
            ],
            triggers_costume=show_healthy,
            ambient_data={"homelab_down": 0, "homelab_total": len(targets)},
            live_poll_seconds=60,
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="homelab_outage",
                label="Simulate Homelab Alert",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="OPS ALERT",
                    summary="Jellyfin & AdGuard healthcheck failed (HTTP 503)!",
                    details="Homelab alert triggered. Skull HUD flashing on visor.",
                    preferred_emotion="alert",
                    fallback_captions=[
                        "AdGuard DNS just blinked! Grabbing hard hat and SSH keys.",
                        "Homelab HTTP 503! Cancelling chill mode immediately.",
                    ],
                ),
            ),
            Scenario(
                id="homelab_fixing",
                label="Simulate Fixing Outage",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="FIXING",
                    summary="Furiously debugging Docker Compose networking at the terminal!",
                    details="Mechanical keyboard at 120 WPM, logs flying everywhere.",
                    preferred_emotion="fixing",
                    fallback_captions=[
                        "Typing 120 WPM to rescue Docker before anyone notices.",
                    ],
                ),
            ),
            Scenario(
                id="homelab_resolved",
                label="Simulate Ops Resolved",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="RESOLVED",
                    summary="All homelab services recovered and green!",
                    details="Zero alerts remaining; victory fist pump.",
                    preferred_emotion="resolved",
                    fallback_captions=[
                        "Outage fixed! Calling it scheduled maintenance from now on.",
                    ],
                ),
            ),
        ]
