"""Unit tests for `fc_barcelona` v1.3.0: timeless pre-match captions & timed GOAL! window."""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "fc_barcelona"
TZ = ZoneInfo("Europe/Stockholm")


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_fc_barcelona_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_prematch_captions_have_no_exact_minute_countdowns() -> None:
    plugin = _load_plugin()
    kickoff = datetime(2026, 12, 15, 21, 0, tzinfo=TZ)
    countdown_re = re.compile(r"\b\d+(?:\.\d+)?\s*(?:h|hr|hrs|hour|hours|m|min|mins|minute|minutes)\b", re.I)

    for mins_before, expected_emotion in (
        (300, "rewatch"),
        (180, "fifa"),
        (120, "predictions"),
        (60, "beer"),
        (15, "nervous"),
    ):
        ctx = plugin._build_prematch_context(
            match_id="m1",
            league_name="La Liga",
            opp_name="Real Madrid",
            kickoff_hhmm=kickoff.strftime("%H:%M"),
            mins_to_kickoff=mins_before,
        )
        assert ctx.preferred_emotion == expected_emotion
        assert ctx.info_line == "FCB vs Madrid 21:00"
        assert not countdown_re.search(ctx.summary), f"Countdown leaked in summary: {ctx.summary}"
        for cap in ctx.fallback_captions:
            assert not countdown_re.search(cap), f"Countdown leaked in fallback: {cap}"


def test_timed_goal_window_lifts_after_45_seconds_and_no_false_goal_on_restart() -> None:
    plugin = _load_plugin()
    kickoff = datetime(2026, 12, 15, 21, 0, tzinfo=TZ)

    # 1. Cold start mid-match while Barca is already leading 1-0 -> LIVE, NOT false GOAL!
    t_mid = datetime(2026, 12, 15, 21, 55, 0, tzinfo=TZ)
    ctx_init = plugin._build_live_context(
        match_id="m42",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_mid,
        state="in",
        status_name="STATUS_SECOND_HALF",
        detail="55'",
        b_score=1,
        o_score=0,
        goal_celebration_seconds=45,
    )
    assert ctx_init.badge == "LIVE 1-0"
    assert ctx_init.info_line == "LIVE FCB 1-0 55'"
    assert ctx_init.live_poll_seconds == 30

    # 2. Barca scores -> 2-0! GOAL! triggers with 15s poll
    t_goal = t_mid + timedelta(minutes=8)
    ctx_goal = plugin._build_live_context(
        match_id="m42",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_goal,
        state="in",
        status_name="STATUS_SECOND_HALF",
        detail="63'",
        b_score=2,
        o_score=0,
        latest_goal="Lamine Yamal (63')",
        goal_celebration_seconds=45,
    )
    assert ctx_goal.badge == "GOAL! 2-0"
    assert ctx_goal.preferred_emotion == "celebrating"
    assert ctx_goal.info_line == "GOAL! FCB 2-0 63'"
    assert ctx_goal.live_poll_seconds == 15

    # 3. 20 seconds later -> still in GOAL! celebration window (same signature, minute updated)
    ctx_hold = plugin._build_live_context(
        match_id="m42",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_goal + timedelta(seconds=20),
        state="in",
        status_name="STATUS_SECOND_HALF",
        detail="64'",
        b_score=2,
        o_score=0,
        goal_celebration_seconds=45,
    )
    assert ctx_hold.badge == "GOAL! 2-0"
    assert ctx_hold.event_signature == ctx_goal.event_signature
    assert ctx_hold.info_line == "GOAL! FCB 2-0 64'"

    # 4. 46 seconds after goal -> GOAL! lifts cleanly back to normal LIVE match view
    ctx_lifted = plugin._build_live_context(
        match_id="m42",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_goal + timedelta(seconds=46),
        state="in",
        status_name="STATUS_SECOND_HALF",
        detail="64'",
        b_score=2,
        o_score=0,
        goal_celebration_seconds=45,
    )
    assert ctx_lifted.badge == "LIVE 2-0"
    assert ctx_lifted.info_line == "LIVE FCB 2-0 64'"
    assert ctx_lifted.event_signature == "barca:m42:live:2-0"
    assert ctx_lifted.live_poll_seconds == 30


def test_full_time_yields_after_90_seconds_and_skips_stale_restart() -> None:
    plugin = _load_plugin()
    kickoff = datetime(2026, 12, 15, 21, 0, tzinfo=TZ)
    t_live = datetime(2026, 12, 15, 22, 48, 0, tzinfo=TZ)

    # Track live match right before full time
    ctx_live = plugin._build_live_context(
        match_id="m99",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_live,
        state="in",
        status_name="STATUS_SECOND_HALF",
        detail="90+3'",
        b_score=2,
        o_score=0,
    )
    assert ctx_live is not None and ctx_live.badge == "LIVE 2-0"

    # Match finishes -> shows Full-Time wrap-up with 30s poll
    t_ft = t_live + timedelta(minutes=2)
    ctx_ft = plugin._build_live_context(
        match_id="m99",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_ft,
        state="post",
        status_name="STATUS_FULL_TIME",
        detail="FT",
        b_score=2,
        o_score=0,
        full_time_display_seconds=90,
    )
    assert ctx_ft is not None
    assert ctx_ft.badge == "FT 2-0 WIN"
    assert ctx_ft.live_poll_seconds == 30

    # 45 seconds later -> still showing FT
    ctx_ft_mid = plugin._build_live_context(
        match_id="m99",
        league_name="La Liga",
        opp_name="Girona",
        kickoff_local=kickoff,
        now=t_ft + timedelta(seconds=45),
        state="post",
        status_name="STATUS_FULL_TIME",
        detail="FT",
        b_score=2,
        o_score=0,
        full_time_display_seconds=90,
    )
    assert ctx_ft_mid is not None and ctx_ft_mid.badge == "FT 2-0 WIN"

    # 95 seconds after FT -> yields cleanly (returns None) so Sloth moves on!
    assert (
        plugin._build_live_context(
            match_id="m99",
            league_name="La Liga",
            opp_name="Girona",
            kickoff_local=kickoff,
            now=t_ft + timedelta(seconds=95),
            state="post",
            status_name="STATUS_FULL_TIME",
            detail="FT",
            b_score=2,
            o_score=0,
            full_time_display_seconds=90,
        )
        is None
    )

    # Cold start right after a match is already finished (e.g. 2.1h past kickoff) -> skips FT immediately
    plugin_fresh = _load_plugin()
    assert (
        plugin_fresh._build_live_context(
            match_id="m_old",
            league_name="La Liga",
            opp_name="Girona",
            kickoff_local=kickoff,
            now=kickoff + timedelta(hours=2, minutes=6),
            state="post",
            status_name="STATUS_FULL_TIME",
            detail="FT",
            b_score=2,
            o_score=0,
            full_time_display_seconds=90,
        )
        is None
    )

