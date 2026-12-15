"""FC Barcelona real-time fixture, 6h pre-match rituals, kickoff, half-time, goal, and full-time plugin."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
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


def _short_opp(opp_name: str, max_len: int = 10) -> str:
    clean = (opp_name or "rivals").strip()
    if len(clean) <= max_len:
        return clean
    parts = clean.split()
    if len(parts) >= 2 and parts[0].lower() in {"real", "fc", "cf", "cd", "ud", "rcd", "ca", "sd", "deportivo", "atletico"}:
        tail = " ".join(parts[1:])
        if len(tail) <= max_len:
            return tail
        return tail[:max_len]
    return clean[:max_len]


class Plugin(BasePlugin):
    def __init__(self, manifest, plugin_dir) -> None:
        super().__init__(manifest, plugin_dir)
        # match_id -> (barca_score, opp_score, phase)
        self._match_state: dict[str, tuple[int, int, str]] = {}
        # match_id -> (expires_at, barca_score, opp_score, scorer_note)
        self._goal_until: dict[str, tuple[datetime, int, int, str]] = {}
        # match_id -> expires_at for short Full-Time wrap-up banner (default 90s)
        self._ft_until: dict[str, datetime] = {}
        self._ft_done: set[str] = set()

    def _build_prematch_context(
        self,
        *,
        match_id: str,
        league_name: str,
        opp_name: str,
        kickoff_hhmm: str,
        mins_to_kickoff: float,
    ) -> PluginContext:
        """Staged pre-match rituals using timeless phrasing (never exact minute countdowns)."""
        opp_short = _short_opp(opp_name, 10)
        no_countdown_rule = (
            " Do not mention exact minutes or hours remaining in the caption; "
            f"refer only to match day or fixed kickoff time {kickoff_hhmm}."
        )

        # Stage 1: > 4h before kickoff -> Rewatching classic Barca matches with popcorn
        if mins_to_kickoff > 240:
            return PluginContext(
                badge="REWATCH",
                summary=f"Match day vs {opp_name} ({kickoff_hhmm}): rewatching classic Barca highlights with popcorn!",
                details=(
                    f"Kickoff at {kickoff_hhmm} ({league_name} vs {opp_name}). "
                    f"Hyping up by rewatching classic Pep tiki-taka goals and historic comebacks.{no_countdown_rule}"
                ),
                preferred_emotion="rewatch",
                fallback_captions=[
                    f"Barca vs {opp_short} at {kickoff_hhmm}! Rewatching classic highlights.",
                    "Popcorn ready, classic Barca remontadas queued for match day.",
                ],
                event_signature=f"barca:{match_id}:pre:rewatch",
                live_poll_seconds=300,
                info_line=f"FCB vs {opp_short} {kickoff_hhmm}",
            )

        # Stage 2: 4h to 2.5h before kickoff -> Playing FIFA / EA FC warmup
        if mins_to_kickoff > 150:
            return PluginContext(
                badge="FIFA WARMUP",
                summary=f"Match day vs {opp_name} ({kickoff_hhmm}): warming up on FIFA as Barca!",
                details=(
                    f"Kickoff at {kickoff_hhmm} ({league_name} vs {opp_name}). "
                    f"Simulating tonight's tactics on console for serious pre-match research.{no_countdown_rule}"
                ),
                preferred_emotion="fifa",
                fallback_captions=[
                    f"Simulating Barca vs {opp_short} on FIFA. Up 4-0 already.",
                    "Pre-match FIFA warmup: calling it serious tactical research.",
                ],
                event_signature=f"barca:{match_id}:pre:fifa",
                live_poll_seconds=300,
                info_line=f"FCB vs {opp_short} {kickoff_hhmm}",
            )

        # Stage 3: 2.5h to 1.5h before kickoff -> Friendly zero-money scoreline predictions
        if mins_to_kickoff > 90:
            return PluginContext(
                badge="PREDICTIONS",
                summary=f"Match day vs {opp_name} ({kickoff_hhmm}): locking in friendly scoreline predictions (just for fun, zero money)!",
                details=(
                    f"Kickoff at {kickoff_hhmm} ({league_name} vs {opp_name}). "
                    f"Debating 3-1 scorelines and first goalscorer picks with friends strictly for bragging rights, no money involved.{no_countdown_rule}"
                ),
                preferred_emotion="predictions",
                fallback_captions=[
                    f"Friendly guess: Barca 3-1 {opp_short}! Pure glory, zero cash.",
                    "Locking in my 3-1 prediction for bragging rights only.",
                ],
                event_signature=f"barca:{match_id}:pre:predictions",
                live_poll_seconds=240,
                info_line=f"FCB vs {opp_short} {kickoff_hhmm}",
            )

        # Stage 4: 1.5h to 30m before kickoff -> Cold match-day beer & snacks
        if mins_to_kickoff > 30:
            return PluginContext(
                badge="MATCH BREW",
                summary=f"Match day vs {opp_name} ({kickoff_hhmm}): jersey on, cold match-day beer poured!",
                details=(
                    f"Kickoff at {kickoff_hhmm} ({league_name} vs {opp_name}). "
                    f"Cracking a cold beer, setting up snacks, and getting ready to mute work Slack.{no_countdown_rule}"
                ),
                preferred_emotion="beer",
                fallback_captions=[
                    f"Jersey on, cold beer poured! Barca vs {opp_short} at {kickoff_hhmm}.",
                    "Cheers to match night! Closing work tabs before kickoff.",
                ],
                event_signature=f"barca:{match_id}:pre:beer",
                live_poll_seconds=180,
                info_line=f"FCB vs {opp_short} {kickoff_hhmm}",
            )

        # Stage 5: Final 30m before kickoff -> Lineup drop & scarf nerves (fast 30s poll in final 15m!)
        poll_s = 30 if mins_to_kickoff <= 15 else 90
        return PluginContext(
            badge=f"FCB {kickoff_hhmm}",
            summary=f"Almost kickoff! FC Barcelona vs {opp_name} starts soon at {kickoff_hhmm} ({league_name}).",
            details=(
                f"Starting XI dropped for {league_name} vs {opp_name} (kickoff {kickoff_hhmm}). "
                f"Gripping scarf nervously.{no_countdown_rule}"
            ),
            preferred_emotion="nervous",
            fallback_captions=[
                f"Barca vs {opp_short} at {kickoff_hhmm}! Pre-match nerves engaged.",
                f"Almost kickoff vs {opp_short}! Slack officially muted.",
            ],
            event_signature=f"barca:{match_id}:pre:nerves",
            live_poll_seconds=poll_s,
            info_line=f"FCB vs {opp_short} {kickoff_hhmm}",
        )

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
        goal_celebration_seconds: int = 45,
        full_time_display_seconds: int = 90,
    ) -> PluginContext | None:
        """Build a real-time PluginContext with Staged Pre-Match / Kickoff / Timed Goal / Half-Time / Timed Full-Time."""
        kickoff_hhmm = kickoff_local.strftime("%H:%M")
        opp_short = _short_opp(opp_name, 11)
        bs = b_score if b_score is not None else 0
        os_ = o_score if o_score is not None else 0
        prev = self._match_state.get(match_id)

        # 1. FULL TIME / MATCH FINISHED (brief 1-2 min wrap-up, then yield back to normal Sloth behaviors)
        if state == "post" or "FULL_TIME" in status_name or "FINAL" in status_name:
            self._goal_until.pop(match_id, None)
            if match_id in self._ft_done:
                return None

            ft_hold = self._ft_until.get(match_id)
            if ft_hold is None:
                # If ByteSloth started up long after a finished match (> 2.3h past kickoff), don't show stale FT
                hours_since_kickoff = (now - kickoff_local).total_seconds() / 3600.0
                if prev is None and hours_since_kickoff > 2.3:
                    self._ft_done.add(match_id)
                    return None
                ft_secs = max(30, min(600, int(full_time_display_seconds)))
                ft_hold = now + timedelta(seconds=ft_secs)
                self._ft_until[match_id] = ft_hold
            elif now >= ft_hold:
                self._ft_until.pop(match_id, None)
                self._ft_done.add(match_id)
                return None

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
                    live_poll_seconds=30,
                    info_line=f"FT {bs}-{os_} vs {opp_short}",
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
                    live_poll_seconds=30,
                    info_line=f"FT {bs}-{os_} vs {opp_short}",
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
                live_poll_seconds=30,
                info_line=f"FT {bs}-{os_} vs {opp_short}",
            )

        # 2. HALF-TIME
        if "HALFTIME" in status_name or detail.upper() == "HT":
            self._goal_until.pop(match_id, None)
            self._match_state[match_id] = (bs, os_, "ht")
            return PluginContext(
                badge=f"HT {bs}-{os_}",
                summary=f"HALF-TIME: FC Barcelona {bs}-{os_} {opp_name} ({league_name}).",
                details=f"Half-time break vs {opp_name}. Refill drink before second half.",
                preferred_emotion="celebrating" if bs > os_ else "nervous",
                fallback_captions=[
                    f"Half-time {bs}-{os_} vs {opp_name}! Quick drink refill.",
                    f"HT {bs}-{os_}: breathing slowly before the second half starts.",
                ],
                event_signature=f"barca:{match_id}:ht:{bs}-{os_}",
                live_poll_seconds=30,
                info_line=f"HT {bs}-{os_} vs {opp_short}",
            )

        # 3. LIVE MATCH (KICKOFF / TIMED GOAL / CONCEDED / LIVE ACTION)
        if state == "in":
            prev_bs, prev_os, prev_phase = prev if prev else (bs, os_, "live")
            hold_secs = max(15, min(180, int(goal_celebration_seconds)))

            # Newly scored Barca goal (only when transitioning from an earlier known score)
            if prev is not None and bs > prev_bs:
                self._match_state[match_id] = (bs, os_, "live")
                scorer_note = f" Scorer: {latest_goal}." if latest_goal else ""
                self._goal_until[match_id] = (
                    now + timedelta(seconds=hold_secs),
                    bs,
                    os_,
                    scorer_note,
                )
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
                    live_poll_seconds=15,
                    info_line=f"GOAL! FCB {bs}-{os_} {detail}".strip(),
                )

            # Opponent scored -> immediately cancel any active Barca goal banner
            if prev is not None and os_ > prev_os:
                self._goal_until.pop(match_id, None)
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
                    info_line=f"LIVE FCB {bs}-{os_} {detail}".strip(),
                )

            # Active GOAL! celebration window (lifts automatically after ~30-60s)
            goal_hold = self._goal_until.get(match_id)
            if goal_hold is not None:
                expires_at, g_bs, g_os, g_scorer = goal_hold
                if now < expires_at and g_bs == bs and g_os == os_:
                    self._match_state[match_id] = (bs, os_, "live")
                    return PluginContext(
                        badge=f"GOAL! {bs}-{os_}",
                        summary=f"GOOOAL BARCA! Barcelona {bs}-{os_} {opp_name} ({detail})!{g_scorer}",
                        details=f"FC Barcelona just scored in {league_name} vs {opp_name}!{g_scorer}",
                        preferred_emotion="celebrating",
                        fallback_captions=[
                            f"GOOOAL BARCA! {bs}-{os_} vs {opp_name}! Visca el Barca!",
                            f"BARCA SCORES! {bs}-{os_} ({detail})! Jumping off the desk!",
                        ],
                        event_signature=f"barca:{match_id}:goal_barca:{bs}-{os_}",
                        live_poll_seconds=15,
                        info_line=f"GOAL! FCB {bs}-{os_} {detail}".strip(),
                    )
                self._goal_until.pop(match_id, None)

            phase = "2h" if prev_phase == "ht" else "live"
            self._match_state[match_id] = (bs, os_, phase)
            if prev is not None and prev_phase == "pre":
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
                    info_line=f"LIVE FCB {bs}-{os_} {detail}".strip() if detail else f"KICKOFF vs {opp_short}",
                )

            return PluginContext(
                badge=f"LIVE {bs}-{os_}",
                summary=f"LIVE: FC Barcelona {bs}-{os_} {opp_name} ({league_name}).",
                details=(
                    f"Match in progress ({detail}) against {opp_name}. "
                    f"Avoid mentioning exact match minute in the caption because the bottom info block updates live."
                ),
                preferred_emotion="celebrating" if bs > os_ else "nervous",
                fallback_captions=[
                    f"LIVE {bs}-{os_} vs {opp_name}! Heart rate climbing.",
                ],
                event_signature=f"barca:{match_id}:{phase}:{bs}-{os_}",
                live_poll_seconds=30,
                info_line=f"LIVE FCB {bs}-{os_} {detail}".strip(),
            )

        # 4. STAGED PRE-MATCH COUNTDOWN
        mins_to_kickoff = (kickoff_local - now).total_seconds() / 60.0
        self._match_state[match_id] = (0, 0, "pre")
        return self._build_prematch_context(
            match_id=match_id,
            league_name=league_name,
            opp_name=opp_name,
            kickoff_hhmm=kickoff_hhmm,
            mins_to_kickoff=mins_to_kickoff,
        )

    async def _fetch_espn_live(
        self,
        now: datetime,
        team_id: str,
        pre_hours: float,
        post_hours: float,
        goal_celebration_seconds: int = 45,
        full_time_display_seconds: int = 90,
    ) -> PluginContext | None:
        async with httpx.AsyncClient(timeout=6.0) as client:
            for league_slug, league_name in ESPN_LEAGUES:
                sb_url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_slug}/scoreboard"
                events: list[dict[str, Any]] = []
                try:
                    sb_resp = await client.get(sb_url)
                    if sb_resp.status_code == 200:
                        events.extend(sb_resp.json().get("events") or [])
                except Exception as exc:
                    logger.debug("ESPN scoreboard failed for %s: %s", league_slug, exc)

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
                        goal_celebration_seconds=goal_celebration_seconds,
                        full_time_display_seconds=full_time_display_seconds,
                    )
        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        if settings.get("use_live_espn", True):
            team_id = str(settings.get("team_id", "83")).strip() or "83"
            pre_h = float(settings.get("pre_match_hours", 6))
            post_h = float(settings.get("post_match_hours", 4))
            goal_secs = int(float(settings.get("goal_celebration_seconds", 45)))
            ft_secs = int(float(settings.get("full_time_display_seconds", 90)))
            live = await self._fetch_espn_live(now, team_id, pre_h, post_h, goal_secs, ft_secs)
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
            preferred_emotion="beer",
            fallback_captions=[
                "Visca el Barca! Match day jersey on and Slack muted soon.",
                "Match day vibes! Rewatching highlights until kickoff.",
            ],
            event_signature=f"barca:manual:{today_str}",
            info_line=f"FCB MATCH DAY ({comp[:8]})",
        )

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="barca_prematch_rewatch",
                label="Barca: Rewatch Classics",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="REWATCH",
                    summary="Match day! Rewatching classic Barca highlights with popcorn before tonight's kickoff.",
                    details="Hyping up with Pep-era tiki-taka and historic remontadas.",
                    preferred_emotion="rewatch",
                    fallback_captions=[
                        "Popcorn out, classic Barca remontadas queued for match day!",
                    ],
                    event_signature="sim:barca:pre:rewatch",
                    info_line="FCB vs Madrid 21:00",
                ),
            ),
            Scenario(
                id="barca_prematch_fifa",
                label="Barca: FIFA Warmup",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="FIFA WARMUP",
                    summary="Match day! Simulating tonight's Barca match on FIFA.",
                    details="Calling console gaming serious tactical research before kickoff.",
                    preferred_emotion="fifa",
                    fallback_captions=[
                        "Simulating tonight's Barca lineup on FIFA. Up 4-0 already.",
                    ],
                    event_signature="sim:barca:pre:fifa",
                    info_line="FCB vs Madrid 21:00",
                ),
            ),
            Scenario(
                id="barca_prematch_predictions",
                label="Barca: Fun Predictions",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="PREDICTIONS",
                    summary="Match day! Locking in friendly zero-money 3-1 scoreline predictions.",
                    details="Pure bragging rights with friends, no money involved.",
                    preferred_emotion="predictions",
                    fallback_captions=[
                        "Calling a 3-1 Barca win! Pure bragging rights, zero cash.",
                    ],
                    event_signature="sim:barca:pre:predictions",
                    info_line="FCB vs Madrid 21:00",
                ),
            ),
            Scenario(
                id="barca_prematch_beer",
                label="Barca: Match-Day Beer",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="MATCH BREW",
                    summary="Match night! Jersey on, cold match-day beer poured.",
                    details="Snacks ready, closing work tabs before kickoff.",
                    preferred_emotion="beer",
                    fallback_captions=[
                        "Jersey on, cold beer poured! Visca el Barca!",
                    ],
                    event_signature="sim:barca:pre:beer",
                    info_line="FCB vs Madrid 21:00",
                ),
            ),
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
                    info_line="KICKOFF vs Madrid",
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
                    info_line="GOAL! FCB 2-1 78'",
                ),
            ),
            Scenario(
                id="barca_halftime",
                label="Simulate Barca Half-Time",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="HT 1-1",
                    summary="HALF-TIME: FC Barcelona 1-1 Real Madrid (La Liga).",
                    details="Tense 1-1 at the break. Quick refill before second half.",
                    preferred_emotion="nervous",
                    fallback_captions=[
                        "Half-time 1-1! Grabbing a refill before second-half chaos.",
                    ],
                    event_signature="sim:barca:ht:1-1",
                    info_line="HT 1-1 vs Madrid",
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
                    info_line="FT 3-1 vs Madrid",
                ),
            ),
        ]
