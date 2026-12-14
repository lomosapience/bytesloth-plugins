"""FC Barcelona real-time fixture, kickoff, half-time, goal, and full-time plugin (keyless ESPN API)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from app.core.plugin_base import BasePlugin, PluginContext, Scenario

logger = logging.getLogger(__name__)

ESPN_LEAGUES: tuple[tuple[str, str], ...] = (
    ("esp.1", "La Liga"),
    ("uefa.champions", "Champions League"),
    ("esp.copa_del_rey", "Copa del Rey"),
)


def _parse_score(comp_entry: dict[str, Any]) -> int | None:
    raw = comp_entry.get("score")
    if isinstance(raw, dict):
        val = raw.get("value")
        if val is not None:
            try:
                return int(float(val))
            except (TypeError, ValueError):
                return None
        disp = raw.get("displayValue")
        if disp is not None and str(disp).isdigit():
            return int(disp)
    if raw is not None:
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None
    return None


def _latest_goal_detail(comp: dict[str, Any]) -> str:
    """Extract latest goal scorer & clock minute from ESPN competition details if present."""
    details = comp.get("details") or []
    goals = [d for d in details if d.get("scoringPlay")]
    if not goals:
        return ""
    last = goals[-1]
    clock = (last.get("clock") or {}).get("displayValue", "")
    athletes = last.get("athletesInvolved") or []
    scorer = athletes[0].get("shortName") or athletes[0].get("displayName", "") if athletes else ""
    if scorer and clock:
        return f"{scorer} ({clock})"
    return scorer or clock


class Plugin(BasePlugin):
    def __init__(self, manifest, plugin_dir) -> None:
        super().__init__(manifest, plugin_dir)
        # match_id -> (barca_score, opp_score, phase)
        self._match_state: dict[str, tuple[int, int, str]] = {}

    def _build_live_context(
        self,
        *,
        match_id: str,
        league_name: str,
        opp_name: str,
        kickoff_local: datetime,
        now: datetime,
        state: str,
        status_name: str,
        detail: str,
        b_score: int | None,
        o_score: int | None,
        latest_goal: str = "",
    ) -> PluginContext:
        """Build a real-time PluginContext with exact Kickoff / Goal / Half-Time / Full-Time signatures."""
        kickoff_hhmm = kickoff_local.strftime("%H:%M")
        bs = b_score if b_score is not None else 0
        os_ = o_score if o_score is not None else 0
        prev = self._match_state.get(match_id)

        # 1. FULL TIME / MATCH FINISHED
        if state == "post" or "FULL_TIME" in status_name or "FINAL" in status_name:
            outcome = "win" if bs > os_ else ("loss" if bs < os_ else "draw")
            self._match_state[match_id] = (bs, os_, f"ft:{outcome}")
            if outcome == "win":
                return PluginContext(
                    badge=f"FT {bs}-{os_} WIN",
                    summary=f"FULL TIME! FC Barcelona beat {opp_name} {bs}-{os_} ({league_name})!",
                    details=f"Match finished ({detail}): Barcelona {bs} - {os_} {opp_name}.",
                    preferred_emotion="trophy" if (bs - os_) >= 3 else "celebrating",
                    fallback_captions=[
                        f"Full time! Barca beat {opp_name} {bs}-{os_}! Visca el Barca!",
                        f"FT {bs}-{os_} vs {opp_name}! Unmuting Slack just to celebrate.",
                    ],
                    event_signature=f"barca:{match_id}:ft:{bs}-{os_}:{outcome}",
                    live_poll_seconds=300,
                )
            if outcome == "loss":
                return PluginContext(
                    badge=f"FT {bs}-{os_}",
                    summary=f"FULL TIME: FC Barcelona lost {bs}-{os_} to {opp_name} ({league_name}).",
                    details=f"Match finished ({detail}): Barcelona {bs} - {os_} {opp_name}.",
                    preferred_emotion="defeat",
                    fallback_captions=[
                        f"Full time {bs}-{os_} vs {opp_name}. Rolling back the weekend.",
                        "Rough final whistle for Barca. Needs immediate comfort coffee.",
                    ],
                    event_signature=f"barca:{match_id}:ft:{bs}-{os_}:{outcome}",
                    live_poll_seconds=300,
                )
            return PluginContext(
                badge=f"FT {bs}-{os_}",
                summary=f"FULL TIME: FC Barcelona drew {bs}-{os_} vs {opp_name} ({league_name}).",
                details=f"Match finished ({detail}): Barcelona {bs} - {os_} {opp_name}.",
                preferred_emotion="nervous",
                fallback_captions=[
                    f"Full time draw {bs}-{os_} vs {opp_name}. Heart rate still high.",
                ],
                event_signature=f"barca:{match_id}:ft:{bs}-{os_}:{outcome}",
                live_poll_seconds=300,
            )

        # 2. HALF-TIME
        if "HALFTIME" in status_name or detail.upper() == "HT":
            self._match_state[match_id] = (bs, os_, "ht")
            return PluginContext(
                badge=f"HT {bs}-{os_}",
                summary=f"HALF-TIME: FC Barcelona {bs}-{os_} {opp_name} ({league_name}).",
                details=f"Half-time break vs {opp_name}. Refill coffee before second half.",
                preferred_emotion="celebrating" if bs > os_ else "nervous",
                fallback_captions=[
                    f"Half-time {bs}-{os_} vs {opp_name}! Quick espresso refill.",
                    f"HT {bs}-{os_}: breathing slowly before the second half starts.",
                ],
                event_signature=f"barca:{match_id}:ht:{bs}-{os_}",
                live_poll_seconds=30,
            )

        # 3. LIVE MATCH (KICKOFF / GOAL / CONCEDED / LIVE ACTION)
        if state == "in":
            prev_bs, prev_os, prev_phase = prev if prev else (0, 0, "pre")

            # Barça just scored a GOAL!
            if bs > prev_bs or (prev is None and bs > 0 and bs >= os_):
                self._match_state[match_id] = (bs, os_, "live")
                scorer_note = f" Scorer: {latest_goal}." if latest_goal else ""
                return PluginContext(
                    badge=f"GOAL! {bs}-{os_}",
                    summary=f"GOOOAL BARCA! Barcelona {bs}-{os_} {opp_name} ({detail})!{scorer_note}",
                    details=f"FC Barcelona just scored in {league_name} vs {opp_name}!{scorer_note}",
                    preferred_emotion="celebrating",
                    fallback_captions=[
                        f"GOOOAL BARCA! {bs}-{os_} vs {opp_name}! Visca el Barca!",
                        f"BARCA SCORES! {bs}-{os_} ({detail})! Jumping off the desk!",
                    ],
                    event_signature=f"barca:{match_id}:goal_barca:{bs}-{os_}",
                    live_poll_seconds=30,
                )

            # Opponent just scored!
            if os_ > prev_os:
                self._match_state[match_id] = (bs, os_, "live")
                scorer_note = f" ({latest_goal})" if latest_goal else ""
                return PluginContext(
                    badge=f"LIVE {bs}-{os_}",
                    summary=f"{opp_name} scored! Barcelona {bs}-{os_} {opp_name} ({detail}){scorer_note}.",
                    details=f"Barca conceded against {opp_name}. High anxiety mode!",
                    preferred_emotion="defeat" if os_ > bs else "nervous",
                    fallback_captions=[
                        f"Ugh, {opp_name} scored ({bs}-{os_})! Gripping scarf tight.",
                        f"{bs}-{os_} vs {opp_name}... defense, please wake up!",
                    ],
                    event_signature=f"barca:{match_id}:goal_opp:{bs}-{os_}",
                    live_poll_seconds=30,
                )

            # Kickoff or 2nd half restart
            phase = "2h" if prev_phase == "ht" else "live"
            self._match_state[match_id] = (bs, os_, phase)
            if prev_phase == "pre":
                return PluginContext(
                    badge="KICKOFF!",
                    summary=f"KICKOFF! FC Barcelona vs {opp_name} ({league_name}) has started!",
                    details=f"Match just kicked off ({detail}). Slack officially muted.",
                    preferred_emotion="nervous",
                    fallback_captions=[
                        f"KICKOFF vs {opp_name}! Slack muted for the next 90 minutes.",
                        f"Game on! Barca vs {opp_name} is underway. Visca el Barca!",
                    ],
                    event_signature=f"barca:{match_id}:kickoff:{bs}-{os_}",
                    live_poll_seconds=30,
                )

            return PluginContext(
                badge=f"LIVE {bs}-{os_}",
                summary=f"LIVE ({detail}): FC Barcelona {bs}-{os_} {opp_name} ({league_name}).",
                details=f"Match in progress ({detail}) against {opp_name}.",
                preferred_emotion="celebrating" if bs > os_ else "nervous",
                fallback_captions=[
                    f"LIVE {bs}-{os_} vs {opp_name} ({detail}). Heart rate climbing.",
                ],
                event_signature=f"barca:{match_id}:{phase}:{bs}-{os_}",
                live_poll_seconds=30,
            )

        # 4. PRE-MATCH BUILDUP (polls faster in final 15 min so kickoff fires on time!)
        mins_to_kickoff = (kickoff_local - now).total_seconds() / 60.0
        self._match_state[match_id] = (0, 0, "pre")
        poll_s = 30 if mins_to_kickoff <= 15 else 180
        return PluginContext(
            badge=f"FCB {kickoff_hhmm}",
            summary=f"Match day! FC Barcelona vs {opp_name} kicks off at {kickoff_hhmm} ({league_name}).",
            details=f"Kickoff in ~{max(0, int(mins_to_kickoff))} min in {league_name} vs {opp_name}.",
            preferred_emotion="nervous",
            fallback_captions=[
                f"Barca vs {opp_name} at {kickoff_hhmm}! Pre-match nerves engaged.",
                f"Kickoff at {kickoff_hhmm} vs {opp_name}! Slack gets muted soon.",
            ],
            event_signature=f"barca:{match_id}:pre",
            live_poll_seconds=poll_s,
        )

    async def _fetch_espn_live(
        self, now: datetime, team_id: str, pre_hours: float, post_hours: float
    ) -> PluginContext | None:
        async with httpx.AsyncClient(timeout=6.0) as client:
            for league_slug, league_name in ESPN_LEAGUES:
                # 1. Check real-time scoreboard first (fastest updates for goals, HT, live clock!)
                sb_url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_slug}/scoreboard"
                events: list[dict[str, Any]] = []
                try:
                    sb_resp = await client.get(sb_url)
                    if sb_resp.status_code == 200:
                        events.extend(sb_resp.json().get("events") or [])
                except Exception as exc:
                    logger.debug("ESPN scoreboard failed for %s: %s", league_slug, exc)

                # 2. Fall back to team schedule if scoreboard didn't include today's fixture
                if not any(
                    any(
                        str(c.get("team", {}).get("id")) == str(team_id)
                        for c in (e.get("competitions") or [{}])[0].get("competitors") or []
                    )
                    for e in events
                ):
                    sched_url = (
                        f"https://site.api.espn.com/apis/site/v2/sports/soccer/"
                        f"{league_slug}/teams/{team_id}/schedule"
                    )
                    try:
                        s_resp = await client.get(sched_url)
                        if s_resp.status_code == 200:
                            events.extend(s_resp.json().get("events") or [])
                    except Exception as exc:
                        logger.debug("ESPN schedule failed for %s: %s", league_slug, exc)

                for ev in events:
                    comp = (ev.get("competitions") or [{}])[0]
                    competitors = comp.get("competitors") or []
                    barca = next(
                        (c for c in competitors if str(c.get("team", {}).get("id")) == str(team_id)),
                        None,
                    )
                    if barca is None:
                        continue

                    date_str = str(ev.get("date", "")).replace("Z", "+00:00")
                    if not date_str:
                        continue
                    try:
                        kickoff_utc = datetime.fromisoformat(date_str)
                        kickoff_local = (
                            kickoff_utc.astimezone(now.tzinfo) if now.tzinfo else kickoff_utc
                        )
                    except ValueError:
                        continue

                    hours_from_kickoff = (now - kickoff_local).total_seconds() / 3600.0
                    status_type = (comp.get("status") or {}).get("type") or {}
                    state = str(status_type.get("state", "pre")).lower()
                    status_name = str(status_type.get("name", "")).upper()

                    if state != "in" and not (-pre_hours <= hours_from_kickoff <= post_hours):
                        continue

                    opp = next(
                        (c for c in competitors if str(c.get("team", {}).get("id")) != str(team_id)),
                        None,
                    )
                    opp_name = (opp or {}).get("team", {}).get("displayName", "rivals")
                    detail = str(status_type.get("shortDetail", ""))
                    match_id = str(ev.get("id") or f"{league_slug}_{kickoff_local.date().isoformat()}")

                    return self._build_live_context(
                        match_id=match_id,
                        league_name=league_name,
                        opp_name=opp_name,
                        kickoff_local=kickoff_local,
                        now=now,
                        state=state,
                        status_name=status_name,
                        detail=detail,
                        b_score=_parse_score(barca),
                        o_score=_parse_score(opp or {}),
                        latest_goal=_latest_goal_detail(comp),
                    )
        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        if settings.get("use_live_espn", True):
            team_id = str(settings.get("team_id", "83")).strip() or "83"
            pre_h = float(settings.get("pre_match_hours", 2))
            post_h = float(settings.get("post_match_hours", 4))
            live = await self._fetch_espn_live(now, team_id, pre_h, post_h)
            if live is not None:
                return live

        today_str = now.date().isoformat()
        dates = [str(d).strip() for d in (settings.get("match_dates") or [])]
        if today_str not in dates:
            return None

        comp = str(settings.get("competition_label", "La Liga"))
        return PluginContext(
            badge="BARCA",
            summary=f"FC Barcelona match day ({comp})!",
            details=f"Barca plays today in {comp}. Visca el Barca — Slack muted for kickoff.",
            preferred_emotion="nervous",
            fallback_captions=[
                "Visca el Barca! Slack is muted until full time.",
                "My CPU temp just spiked. Barca, please hold the lead.",
            ],
            event_signature=f"barca:manual:{today_str}",
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="barca_kickoff",
                label="Simulate Barca Kickoff",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="KICKOFF!",
                    summary="KICKOFF! FC Barcelona vs Real Madrid (El Clasico) just started!",
                    details="0-0 at 1'. Slack muted for the next 90 minutes.",
                    preferred_emotion="nervous",
                    fallback_captions=[
                        "KICKOFF in El Clasico! Slack muted for the next 90 minutes.",
                    ],
                    event_signature="sim:barca:kickoff",
                ),
            ),
            Scenario(
                id="barca_goal",
                label="Simulate Barca GOAL!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="GOAL! 2-1",
                    summary="GOOOAL BARCA! Barcelona 2-1 Real Madrid (78')! Scorer: Lamine Yamal (78').",
                    details="FC Barcelona just scored a late winner!",
                    preferred_emotion="celebrating",
                    fallback_captions=[
                        "GOOOAL BARCA! 2-1 in the 78th minute! Visca el Barca!",
                    ],
                    event_signature="sim:barca:goal:2-1",
                ),
            ),
            Scenario(
                id="barca_halftime",
                label="Simulate Barca Half-Time",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="HT 1-1",
                    summary="HALF-TIME: FC Barcelona 1-1 Real Madrid (La Liga).",
                    details="Tense 1-1 at the break. Quick espresso refill before 2nd half.",
                    preferred_emotion="nervous",
                    fallback_captions=[
                        "Half-time 1-1! Grabbing espresso before second-half chaos.",
                    ],
                    event_signature="sim:barca:ht:1-1",
                ),
            ),
            Scenario(
                id="barca_fulltime",
                label="Simulate Barca Full-Time",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="FT 3-1 WIN",
                    summary="FULL TIME! FC Barcelona beat Real Madrid 3-1 (La Liga)!",
                    details="Statement victory at full time!",
                    preferred_emotion="trophy",
                    fallback_captions=[
                        "Full time 3-1! Three points secured, unmuting Slack to gloat.",
                    ],
                    event_signature="sim:barca:ft:3-1",
                ),
            ),
        ]
