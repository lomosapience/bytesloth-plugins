"""Unit tests for the `tarantino_fan` plugin (9-outfit sprites, curated drops, anniversaries, RSS watch)."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from PIL import Image

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "tarantino_fan"

EXPECTED_OUTFITS = {
    "idle_coffee",
    "pulp_fiction",
    "kill_bill",
    "reservoir_dogs",
    "hollywood_1969",
    "inglourious",
    "django",
    "jackie_brown",
    "director_qt",
}


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_tarantino_fan_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_nine_tarantino_sprites_and_pack_coverage() -> None:
    mod, plugin = _load_plugin()
    assert set(plugin.manifest.sprites.keys()) == EXPECTED_OUTFITS

    # Every one of the 9 sprites has 4 true 1-bit 100x102 animation frames
    for outfit in EXPECTED_OUTFITS:
        for fi in range(4):
            fp = PLUGIN_DIR / "sprites" / outfit / f"frame_{fi}.png"
            assert fp.exists(), f"Missing {fp}"
            with Image.open(fp) as im:
                assert im.size == (100, 102)
                assert im.mode == "1"

    # All 9 outfits are actively used in curated_pack.json & preview scenarios
    pack = plugin._pack()
    used_emotions: set[str] = set()
    for section in ("quotes", "trivia", "soundtracks", "anniversaries"):
        for item in pack[section]:
            used_emotions.add(mod.resolve_outfit_emotion(item.get("mood", "default"), None, EXPECTED_OUTFITS))
    assert used_emotions == EXPECTED_OUTFITS

    preview_emotions = {s.context.preferred_emotion for s in plugin.get_preview_scenarios()}
    assert preview_emotions == EXPECTED_OUTFITS

    # Default and legacy alias resolution
    assert mod.resolve_outfit_emotion("default", None, EXPECTED_OUTFITS) == "idle_coffee"
    assert mod.resolve_outfit_emotion("unknown_mood", None, EXPECTED_OUTFITS) == "idle_coffee"
    assert mod.resolve_outfit_emotion("suit_shades", None, EXPECTED_OUTFITS) == "pulp_fiction"


def test_curated_pack_anti_repeat_anniversaries_and_rss() -> None:
    mod, plugin = _load_plugin()
    pack = plugin._pack()

    # Every curated quote/trivia/soundtrack fits e-ink 70-char ASCII constraint
    for key in ("quotes", "trivia", "soundtracks"):
        assert len(pack[key]) >= 10
        for item in pack[key]:
            assert len(item["text"]) <= 70
            assert item["text"].isascii()

    # Non-repeating rotation cycles quote -> trivia -> soundtrack -> quote
    seen: list[str] = []
    kinds = []
    picked_ids = []
    for i in range(6):
        kind, item, seen = mod.pick_next_daily_item(pack, seen, i)
        kinds.append(kind)
        picked_ids.append(item["id"])
    assert kinds == ["quote", "trivia", "soundtrack", "quote", "trivia", "soundtrack"]
    assert len(set(picked_ids)) == 6

    # Verify birthday (director_qt) & Pulp Fiction & Inglourious anniversaries
    bday = mod.find_anniversary_for_date(pack, datetime(2026, 3, 27, 12, 0))
    assert bday is not None
    assert bday["age"] == 63
    assert bday["mood"] == "director_qt"
    assert "63" in bday["caption"]

    pulp = mod.find_anniversary_for_date(pack, datetime(2026, 10, 14, 12, 0))
    assert pulp is not None
    assert pulp["age"] == 32
    assert pulp["mood"] == "pulp_fiction"

    basterds = mod.find_anniversary_for_date(pack, datetime(2026, 8, 21, 12, 0))
    assert basterds is not None
    assert basterds["mood"] == "inglourious"

    # Optional RSS parser filters strictly to Tarantino-anchored headlines
    now = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
    rss = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Director announces his 10th film in Rome</title>
        <link>https://example.com/other</link>
        <pubDate>Thu, 17 Dec 2026 18:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Quentin Tarantino announces title for his 10th film starring Cliff Booth</title>
        <link>https://example.com/qt10</link>
        <pubDate>Thu, 17 Dec 2026 19:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    hits = mod.parse_tarantino_rss(rss, mod.DEFAULT_NEWS_KEYWORDS, now_utc=now)
    assert len(hits) == 1
    assert "Cliff Booth" in hits[0]["title"]


def test_tarantino_daily_drop_quiet_hours_anniversary_and_news_watch(tmp_path: Path, monkeypatch) -> None:
    mod, plugin = _load_plugin()
    state_file = tmp_path / "qt_state.json"

    cfg = {
        "state_path": str(state_file),
        "daily_drop_enabled": True,
        "daily_drop_time": "18:00",
        "enable_anniversaries": True,
        "enable_news_watch": False,
        "enable_llm_flavor": False,
        "cooldown_min": 180,
        "event_display_minutes": 20,
    }

    # 1. Quiet outside daily_drop_time on a normal day (14:00) -> returns None
    t_quiet = datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)
    assert asyncio.run(plugin.fetch_context(t_quiet, cfg)) is None

    # 2. At 18:05 -> triggers curated daily drop with matching outfit sprite!
    t_drop = datetime(2026, 12, 17, 18, 5, tzinfo=timezone.utc)
    ctx = asyncio.run(plugin.fetch_context(t_drop, cfg))
    assert ctx is not None
    assert ctx.badge == "QT QUOTE"
    assert ctx.preferred_emotion in EXPECTED_OUTFITS
    assert len(ctx.info_line) <= 22

    # 3. After 25m (event expired), same day -> stays quiet (max 1 daily drop/day!)
    assert asyncio.run(plugin.fetch_context(t_drop + timedelta(minutes=25), cfg)) is None

    # 4. Anniversary takeover on Oct 14 (Pulp Fiction release!) fires even outside 18:00
    t_pulp = datetime(2027, 10, 14, 11, 0, tzinfo=timezone.utc)
    ctx_anniv = asyncio.run(plugin.fetch_context(t_pulp, cfg))
    assert ctx_anniv is not None
    assert ctx_anniv.badge == "PULP 1994"
    assert ctx_anniv.preferred_emotion == "pulp_fiction"
    assert "33" in ctx_anniv.info_line

    # 5. Optional news watch (when enabled) triggers once with director_qt outfit
    async def fake_news(now_utc, settings):
        return [{"id": "qtnews:abc", "title": "Quentin Tarantino announces 10th film", "url": "https://example.com"}]

    monkeypatch.setattr(plugin, "_fetch_optional_news", fake_news)
    cfg_news = {**cfg, "enable_news_watch": True, "news_feeds": ["https://example.com/rss"]}
    t_news = datetime(2027, 10, 15, 11, 0, tzinfo=timezone.utc)
    ctx_news = asyncio.run(plugin.fetch_context(t_news, cfg_news))
    assert ctx_news is not None
    assert ctx_news.badge == "QT NEWS"
    assert ctx_news.preferred_emotion == "director_qt"
