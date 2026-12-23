"""Unit tests for the high-signal `tech_radar` plugin."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from app.core.plugin_base import PluginManifest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "tech_radar"


def _load_plugin():
    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    )
    spec = importlib.util.spec_from_file_location("test_tech_radar_provider", PLUGIN_DIR / "provider.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.Plugin(manifest=manifest, plugin_dir=PLUGIN_DIR)


def test_hn_and_rss_signal_filtering_and_cisa_kev() -> None:
    mod, _ = _load_plugin()
    now = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)

    hn_payload = {
        "hits": [
            # Routine minor release -> MUST be ignored despite 'release' keyword
            {"objectID": "101", "title": "SQLite 3.49.1 release notes", "points": 420, "num_comments": 90},
            # Low-point security chatter -> below 180 threshold, ignored
            {"objectID": "102", "title": "Minor CVE-2026-0001 in obscure plugin", "points": 45, "num_comments": 10},
            # Huge 0-day RCE -> PASSES!
            {"objectID": "103", "title": "CVE-2026-9001: Critical RCE 0-day actively exploited (Django4Shell)", "points": 490, "num_comments": 310},
            # Major AI launch -> PASSES!
            {"objectID": "104", "title": "DeepSeek-R2 open weights release", "points": 610, "num_comments": 400},
        ]
    }
    cands = mod.parse_hn_hits(
        hn_payload,
        mod.DEFAULT_SECURITY_KEYWORDS,
        mod.DEFAULT_AI_KEYWORDS,
        min_points_security=180,
        min_points_ai=280,
        include_random_tech=True,
        min_points_interesting=200,
    )
    by_id = {c["id"]: c for c in cands}
    assert by_id["cve:CVE-2026-9001"]["category"] == "security"
    assert by_id["hn:104"]["category"] == "ai"
    assert by_id["hn:101"]["category"] == "tech"  # high-upvoted general tech story, NOT misclassified as AI!
    assert "hn:102" not in by_id

    # RSS parsing: routine policy post ignored, major model release kept
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Our updated AI safety charter for Q4</title>
        <link>https://openai.com/news/charter</link>
        <pubDate>Thu, 17 Dec 2026 18:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Introducing GPT-5 with open weights</title>
        <link>https://openai.com/news/gpt-5</link>
        <pubDate>Thu, 17 Dec 2026 19:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    rss_cands = mod.parse_rss_feed(rss_xml, "OpenAI", "ai", mod.DEFAULT_AI_KEYWORDS, now_utc=now)
    assert len(rss_cands) == 1
    assert "GPT-5" in rss_cands[0]["title"]

    kev_set = mod.parse_cisa_kev_cves({"vulnerabilities": [{"cveID": "CVE-2026-9001"}]})
    assert "CVE-2026-9001" in kev_set


def test_tech_radar_llm_triage_quiet_mode_cooldown_and_ui(tmp_path: Path, monkeypatch) -> None:
    mod, plugin = _load_plugin()
    state_file = tmp_path / "tech_radar_state.json"
    t0 = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)

    cfg = {
        "state_path": str(state_file),
        "poll_interval_sec": 300,
        "cooldown_min": 120,
        "max_alerts_per_cycle": 1,
        "hn_min_points_security": 180,
        "hn_min_points_ai": 280,
        "use_llm_triage": True,
        "llm_min_score": 8,
        "event_display_minutes": 20,
    }

    batch = [
        {
            "id": "hn:201",
            "category": "ai",
            "source": "Hacker News",
            "title": "Minor Claude wrapper UI launched",
            "url": "https://example.com/1",
            "published_at": t0.isoformat(),
            "hn_points": 300,
            "hn_comments": 50,
            "cves": [],
            "kev_verified": False,
            "matched_keywords": ["claude"],
            "official_ai_feed": False,
        }
    ]

    async def fake_fetch(now_utc, settings):
        return [dict(c) for c in batch]

    # 1. LLM rates story 6/10 (< 8) -> stays 100% QUIET (returns None)!
    async def low_score_llm(cand, settings):
        return {
            "score": 6,
            "category": "ai",
            "short_headline": "Minor Claude wrapper",
            "reason": "Routine wrapper, not a major model release.",
            "triaged_by": "Ollama [qwen3]",
        }

    monkeypatch.setattr(plugin, "_fetch_all_candidates", fake_fetch)
    monkeypatch.setattr(plugin, "_triage_candidate_llm", low_score_llm)

    assert asyncio.run(plugin.fetch_context(t0, cfg)) is None

    # 2. Critical CISA KEV 0-day arrives & LLM rates 10/10 -> wakes ByteSloth with zero_day_alarm!
    batch = [
        {
            "id": "cve:CVE-2026-9001",
            "category": "security",
            "source": "Hacker News",
            "title": "CVE-2026-9001 Critical RCE 0-day actively exploited",
            "url": "https://example.com/cve",
            "published_at": (t0 + timedelta(minutes=10)).isoformat(),
            "hn_points": 520,
            "hn_comments": 380,
            "cves": ["CVE-2026-9001"],
            "kev_verified": True,
            "matched_keywords": ["cve-", "rce", "0-day"],
            "official_ai_feed": False,
        }
    ]

    async def high_score_llm(cand, settings):
        return {
            "score": 10,
            "category": "security",
            "short_headline": "CVE-2026-9001 Critical RCE 0-day!",
            "reason": "Industry-wide actively exploited RCE in CISA KEV.",
            "triaged_by": "Ollama [qwen3]",
        }

    monkeypatch.setattr(plugin, "_triage_candidate_llm", high_score_llm)
    plugin._last_poll_at = None

    ctx = asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=10), cfg))
    assert ctx is not None
    assert ctx.triggers_costume is True
    assert ctx.preferred_emotion == "zero_day_alarm"
    assert ctx.badge == "0-DAY!"
    assert "CVE-2026-9001" in ctx.info_line
    assert len(ctx.info_line) <= 22

    # 3. Verify NO extra custom_page tab exists on tech_radar
    assert plugin.manifest.ui_panel is None
    assert not (PLUGIN_DIR / "ui" / "index.html").exists()

    # 4. Another big story arrives within 120m cooldown -> suppressed (no spam!)
    batch = [
        {
            "id": "hn:999",
            "category": "ai",
            "source": "Hacker News",
            "title": "GPT-5 released worldwide",
            "url": "https://openai.com",
            "published_at": (t0 + timedelta(minutes=40)).isoformat(),
            "hn_points": 950,
            "hn_comments": 800,
            "cves": [],
            "kev_verified": False,
            "matched_keywords": ["gpt-"],
            "official_ai_feed": False,
        }
    ]
    plugin._last_poll_at = None
    assert asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=40), cfg)) is None

    # 5. After 120m cooldown expires, a random interesting HN tech story surfaces with radar_listening!
    batch = [
        {
            "id": "hn:777",
            "category": "tech",
            "source": "Hacker News",
            "title": "How we cut Raspberry Pi boot time to 1.8 seconds",
            "url": "https://example.com/pi-boot",
            "published_at": (t0 + timedelta(minutes=150)).isoformat(),
            "hn_points": 340,
            "hn_comments": 120,
            "cves": [],
            "kev_verified": False,
            "matched_keywords": ["hn_front_page"],
            "official_ai_feed": False,
        }
    ]
    plugin._last_poll_at = None
    ctx_tech = asyncio.run(plugin.fetch_context(t0 + timedelta(minutes=150), cfg))
    assert ctx_tech is not None
    assert ctx_tech.badge == "TECH NEWS"
    assert ctx_tech.preferred_emotion == "radar_listening"
    assert ctx_tech.info_line.startswith(("TRENDING:", "NEW:"))
    assert "HN:" not in ctx_tech.info_line
    assert "340p" not in ctx_tech.info_line
    assert len(ctx_tech.info_line) <= 22


def test_format_readable_info_line_clarity_and_bounds() -> None:
    mod, _ = _load_plugin()

    cases = [
        (
            mod.format_readable_info_line(
                "security",
                "CVE-2026-9001 actively exploited",
                cves=["CVE-2026-9001"],
                kev=True,
            ),
            "HACKED CVE-2026-9001",
        ),
        (
            mod.format_readable_info_line("security", "Major cloud breach exposed keys"),
            "HACKED: Major cloud",
        ),
        (
            mod.format_readable_info_line("ai", "DeepSeek-R2 open weights release"),
            "NEW AI: DeepSeek-R2",
        ),
        (
            mod.format_readable_info_line("tech", "SQLite 3.49.1 release notes"),
            "NEW: SQLite 3.49.1",
        ),
        (
            mod.format_readable_info_line("tech", "Cloudflare global outage postmortem"),
            "OUTAGE: Cloudflare",
        ),
        (
            mod.format_readable_info_line("tech", "How we cut Raspberry Pi boot time to 1.8s"),
            "TRENDING: Raspberry Pi",
        ),
    ]
    for got, expected in cases:
        assert got == expected
        assert len(got) <= 22
        assert got.isascii()
        assert "HN:" not in got
        assert "p TECH" not in got
