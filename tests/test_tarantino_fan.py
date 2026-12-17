"""Unit tests for the `tarantino_fan` plugin (curated drops, anniversaries, RSS watch, anti-repeat)."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "tarantino_fan"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_tarantino_fan_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_curated_pack_anti_repeat_anniversaries_and_rss() -> None:
    mod, plugin = _load_plugin()
    pack = plugin._pack()

    # Every curated quote/trivia/soundtrack fits e-ink 70-char ASCII constraint
    for key in ("quotes", "trivia", "soundtracks"):
        assert len(pack[key]) >= 8
        for item in pack[key]:
            assert len(item["text"]) <= 70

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

    # Verify birthday & Pulp Fiction release anniversaries
    bday = mod.find_anniversary_for_date(pack, datetime(2026, 3, 27, 12, 0))
    assert bday is not None
    assert bday["age"] == 63
    assert "63" in bday["caption"]

    pulp = mod.find_anniversary_for_date(pack, datetime(2026, 10, 14, 12, 0))
    assert pulp is not None
    assert pulp["age"] == 32
    assert pulp["mood"] == "pulp_fiction"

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
    assert ctx.preferred_emotion in {"suit_shades", "yellow_tracksuit", "black_tie", "sunglasses"}
    assert len(ctx.info_line) <= 22

    # 3. After 25m (event expired), same day -> stays quiet (max 1 daily drop/day!)
    assert asyncio.run(plugin.fetch_context(t_drop + timedelta(minutes=25), cfg)) is None

    # 4. Anniversary takeover on Oct 14 (Pulp Fiction release!) fires even outside 18:00
    t_pulp = datetime(2027, 10, 14, 11, 0, tzinfo=timezone.utc)
    ctx_anniv = asyncio.run(plugin.fetch_context(t_pulp, cfg))
    assert ctx_anniv is not None
    assert ctx_anniv.badge == "PULP 1994"
    assert ctx_anniv.preferred_emotion == "suit_shades"
    assert "33" in ctx_anniv.info_line

    # 5. Optional news watch (when enabled) triggers once and deduplicates
    async def fake_news(now_utc, settings):
        return [{"id": "qtnews:abc", "title": "Quentin Tarantino announces 10th film", "url": "https://example.com"}]

    monkeypatch.setattr(plugin, "_fetch_optional_news", fake_news)
    cfg_news = {**cfg, "enable_news_watch": True, "news_feeds": ["https://example.com/rss"]}
    t_news = datetime(2027, 10, 15, 11, 0, tzinfo=timezone.utc)
    ctx_news = asyncio.run(plugin.fetch_context(t_news, cfg_news))
    assert ctx_news is not None
    assert ctx_news.badge == "QT NEWS"
    assert ctx_news.preferred_emotion == "sunglasses"
