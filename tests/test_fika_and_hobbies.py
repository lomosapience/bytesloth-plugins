"""Unit tests for `swedish_fika` v1.1.0 and `daily_hobbies` v1.0.0."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from PIL import Image

from app.core.plugin_base import PluginManifest

PLUGINS_ROOT = Path(__file__).resolve().parent.parent / "plugins"
TZ = ZoneInfo("Europe/Stockholm")


def _load_plugin(plugin_id: str):
    pdir = PLUGINS_ROOT / plugin_id
    manifest = PluginManifest.model_validate(
        yaml.safe_load((pdir / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location(f"test_{plugin_id}_provider", pdir / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin(manifest=manifest, plugin_dir=pdir), pdir


def test_swedish_fika_v110_sprites_rotation_and_shared_winter_slots() -> None:
    plugin, pdir = _load_plugin("swedish_fika")
    assert plugin.manifest.version == "1.1.1"
    assert len(plugin.manifest.sprites) == 8

    for em in plugin.manifest.sprites:
        frames = plugin.sprite_frames(em)
        assert len(frames) == 4, f"Expected 4 frames for swedish_fika/{em}"
        for fp in frames:
            assert fp.exists()
            with Image.open(fp) as im:
                assert im.size == (100, 102) and im.mode == "1"

    # Fika windows rotate across all 3 fika poses (fika_cozy, fika_eating, semla_feast)
    fika_emotions = set()
    for day in range(1, 5):
        for minute in (0, 15):
            dt = datetime(2026, 12, day, 15, minute, tzinfo=TZ)
            ctx = asyncio.run(plugin.fetch_context(dt, {"enable_winter_blues": False}))
            assert ctx is not None
            assert ctx.triggers_costume is True
            assert ctx.ambient_data.get("fika_buns_today", 0) >= 2
            assert ctx.stat_deltas and "nordic_grit" in ctx.stat_deltas
            fika_emotions.add(ctx.preferred_emotion)
    assert fika_emotions == {"fika_cozy", "fika_eating", "semla_feast"}

    # Winter builder rotates across new cozy winter poses across hours
    winter_emotions = set()
    for hour in (11, 13, 16, 17, 19, 20, 21, 22):
        for minute in (0, 15, 30, 45):
            dt = datetime(2026, 12, 16, hour, minute, tzinfo=TZ)
            wctx = plugin._build_winter_context(
                dt, temp_c=-2.0, is_subzero=True, is_snow=True, buns_today=4
            )
            winter_emotions.add(wctx.preferred_emotion)
            assert wctx.stat_deltas and "nordic_grit" in wctx.stat_deltas
    assert {"candle_hygge", "glogg_mug", "snow_walk", "winter_blues", "low_battery"}.issubset(
        winter_emotions
    )


def test_daily_hobbies_v100_sprites_rotation_and_toggles() -> None:
    plugin, _ = _load_plugin("daily_hobbies")
    assert plugin.manifest.version == "1.0.1"
    assert len(plugin.manifest.sprites) == 4

    for em in ("workout_gym", "yoga_stretch", "console_gaming", "guitar_jam"):
        frames = plugin.sprite_frames(em)
        assert len(frames) == 4
        for fp in frames:
            assert fp.exists()
            with Image.open(fp) as im:
                assert im.size == (100, 102) and im.mode == "1"

    # Across a full day of 15-minute slots, daily_hobbies hits all 4 activities AND yields some slots to core_hoodie
    seen_activities = set()
    active_slots = 0
    yielded_slots = 0
    start = datetime(2026, 12, 16, 8, 0, tzinfo=TZ)
    cfg = {"hobby_percent": 55, "enable_fitness": True, "enable_gaming": True, "enable_music": True}
    for step in range(64):  # 08:00 -> 24:00 in 15-min increments
        dt = start + timedelta(minutes=15 * step)
        ctx = asyncio.run(plugin.fetch_context(dt, cfg))
        if ctx is None:
            yielded_slots += 1
        else:
            active_slots += 1
            seen_activities.add(ctx.preferred_emotion)

    assert seen_activities == {"workout_gym", "yoga_stretch", "console_gaming", "guitar_jam"}
    assert active_slots > 15 and yielded_slots > 15

    # Respects disabling gaming & music -> only fitness poses ever appear
    fitness_only = set()
    cfg_fit = {"hobby_percent": 100, "enable_fitness": True, "enable_gaming": False, "enable_music": False}
    for step in range(20):
        dt = start + timedelta(minutes=15 * step)
        ctx = asyncio.run(plugin.fetch_context(dt, cfg_fit))
        assert ctx is not None
        fitness_only.add(ctx.preferred_emotion)
    assert fitness_only == {"workout_gym", "yoga_stretch"}
