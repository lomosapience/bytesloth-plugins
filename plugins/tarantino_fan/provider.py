"""Tarantino Cinema Club (`tarantino_fan`) — low-noise, high-personality pop-culture plugin.

Features:
- Zero-network daily cinema drops (curated quotes, deep-cut trivia, iconic vinyl
  soundtrack picks) loaded from `data/curated_pack.json` with persistent anti-repeat
  tracking in `./data/tarantino_fan_state.json`.
- Verified special anniversaries & birthday takeovers (Tarantino's birthday Mar 27,
  Pulp Fiction, Reservoir Dogs, Kill Bill, Inglourious Basterds, Once Upon a Time in
  Hollywood, and the Christmas triple release).
- Optional low-noise RSS news watch (`enable_news_watch: false` by default, 6h poll,
  strict 6s timeout, pure stdlib XML parser, graceful offline fallback).
- Optional local LLM flavor line (`enable_llm_flavor: false` by default) via ByteSloth's
  configured `ModelRouter` chain.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 6.0
TIME_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
DAILY_WINDOW_MINUTES = 45
MAX_SEEN_NEWS = 60

DEFAULT_MOOD_OUTFITS: dict[str, str] = {
    "default": "idle_coffee",
    "pulp_fiction": "pulp_fiction",
    "kill_bill": "kill_bill",
    "reservoir_dogs": "reservoir_dogs",
    "hollywood_1969": "hollywood_1969",
    "inglourious": "inglourious",
    "django": "django",
    "jackie_brown": "jackie_brown",
    "director_qt": "director_qt",
}

LEGACY_SPRITE_ALIASES: dict[str, str] = {
    "suit_shades": "pulp_fiction",
    "yellow_tracksuit": "kill_bill",
    "black_tie": "reservoir_dogs",
    "sunglasses": "hollywood_1969",
    "black_tie_classic": "inglourious",
}

DEFAULT_NEWS_KEYWORDS = [
    "tarantino",
    "cliff booth",
    "10th film",
    "tenth film",
    "pulp fiction",
    "kill bill",
]


class FlavorOutput(BaseModel):
    """Structured LLM flavor line output (zero defaults for Gemini Structured Outputs compatibility)."""

    caption: str


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _hhmm_to_minutes(hhmm: str) -> int | None:
    m = TIME_HHMM_RE.match(str(hhmm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_any_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = _parse_iso(raw)
    if dt is not None:
        return dt
    try:
        parsed = email.utils.parsedate_to_datetime(str(raw).strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _clean_list(raw: Any, defaults: list[str]) -> list[str]:
    if isinstance(raw, str):
        vals = [x.strip() for x in re.split(r"[\r\n,]+", raw) if x.strip()]
        return vals or list(defaults)
    if isinstance(raw, list):
        vals = [str(x).strip() for x in raw if str(x).strip()]
        return vals or list(defaults)
    return list(defaults)


def resolve_outfit_emotion(
    mood: str,
    mood_outfits: dict[str, Any] | None = None,
    valid_sprites: set[str] | None = None,
) -> str:
    """Resolve a logical Tarantino film mood to a valid sprite emotion key."""
    merged = dict(DEFAULT_MOOD_OUTFITS)
    if isinstance(mood_outfits, dict):
        for k, v in mood_outfits.items():
            if str(k).strip() and str(v).strip():
                merged[str(k).strip()] = str(v).strip()
    key = str(mood or "").strip() or "default"
    default_sprite = merged.get("default", "idle_coffee")
    candidate = merged.get(key, LEGACY_SPRITE_ALIASES.get(key, default_sprite))
    candidate = LEGACY_SPRITE_ALIASES.get(candidate, candidate)
    if valid_sprites and candidate not in valid_sprites:
        if default_sprite in valid_sprites:
            return default_sprite
        return "idle_coffee" if "idle_coffee" in valid_sprites else next(iter(valid_sprites))
    return candidate


def find_anniversary_for_date(
    pack: dict[str, Any], now: datetime
) -> dict[str, Any] | None:
    """Return matching birthday or classic film release anniversary for `now`'s month/day."""
    for item in pack.get("anniversaries") or []:
        if not isinstance(item, dict):
            continue
        if int(item.get("month", 0)) == now.month and int(item.get("day", 0)) == now.day:
            age = max(1, now.year - int(item.get("year", now.year)))
            return {
                **item,
                "age": age,
                "info_line": sanitize_caption(
                    str(item.get("info_template") or item.get("title", "QT ANNIV")).format(age=age),
                    max_length=22,
                ),
                "caption": sanitize_caption(
                    str(item.get("caption_template") or item.get("title", "")).format(age=age),
                    max_length=70,
                ),
            }
    return None


def parse_tarantino_rss(
    xml_text: str,
    keywords: list[str],
    now_utc: datetime | None = None,
    max_age_hours: float = 48.0,
) -> list[dict[str, Any]]:
    """Parse an RSS/Atom feed for major Tarantino film/release headlines (pure stdlib XML)."""
    if not xml_text or "<" not in xml_text:
        return []
    now = _to_utc(now_utc)
    kws = [k.strip().lower() for k in keywords if k.strip()]
    if not kws:
        return []

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    entries = [el for el in root.iter() if _local_tag(el.tag) in {"item", "entry"}]
    matches: list[dict[str, Any]] = []
    for entry in entries[:25]:
        title = ""
        link = ""
        pub_raw = ""
        for child in entry:
            ct = _local_tag(child.tag)
            txt = (child.text or "").strip()
            if ct == "title" and txt and not title:
                title = txt
            elif ct == "link":
                href = (child.attrib.get("href") or "").strip()
                if href and not link:
                    link = href
                elif txt and not link:
                    link = txt
            elif ct in {"pubdate", "published", "updated", "date"} and txt and not pub_raw:
                pub_raw = txt

        if not title:
            continue
        pub_dt = _parse_any_date(pub_raw)
        if pub_dt is not None and (now - pub_dt).total_seconds() > max_age_hours * 3600.0:
            continue

        low = title.lower()
        if not any(kw in low for kw in kws):
            continue

        # Require at least one Tarantino anchor so generic "10th film" headlines don't false-trigger
        if "tarantino" not in low and "pulp fiction" not in low and "kill bill" not in low and "cliff booth" not in low:
            continue

        digest = hashlib.sha256(re.sub(r"[^a-z0-9]+", " ", low).strip().encode("utf-8")).hexdigest()[:12]
        matches.append(
            {
                "id": f"qtnews:{digest}",
                "title": sanitize_caption(title, max_length=120),
                "url": link,
                "published_at": pub_dt.isoformat() if pub_dt else now.isoformat(),
            }
        )
    return matches


def pick_next_daily_item(
    pack: dict[str, Any],
    seen_ids: list[str],
    cycle_index: int,
) -> tuple[str, dict[str, Any], list[str]]:
    """Select the next non-repeating curated quote, trivia, or soundtrack pick.

    Cycles cleanly across `quote -> trivia -> soundtrack` and only resets seen IDs
    after every curated item has been shown once.
    """
    buckets = [
        ("quote", list(pack.get("quotes") or [])),
        ("trivia", list(pack.get("trivia") or [])),
        ("soundtrack", list(pack.get("soundtracks") or [])),
    ]
    seen_set = set(seen_ids)
    total_all = sum(len(items) for _, items in buckets)
    if total_all == 0:
        raise ValueError("Curated Tarantino pack is empty")

    # Try preferred rotating kind first, then fall back to any other bucket with unseen items
    order = [buckets[(cycle_index + offset) % len(buckets)] for offset in range(len(buckets))]
    for kind, items in order:
        unseen = [it for it in items if it.get("id") not in seen_set]
        if unseen:
            chosen = unseen[0]
            new_seen = list(seen_ids) + [str(chosen["id"])]
            return kind, chosen, new_seen

    # Entire deck enjoyed — reset seen deck cleanly and start a fresh pass
    kind, items = order[0]
    chosen = items[0]
    return kind, chosen, [str(chosen["id"])]


class Plugin(BasePlugin):
    """Low-noise Tarantino Cinema Club plugin for ByteSloth."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._pack_cache: dict[str, Any] | None = None
        self._last_news_poll_at: datetime | None = None

    def _pack(self) -> dict[str, Any]:
        if self._pack_cache is None:
            pack_path = self.plugin_dir / "data" / "curated_pack.json"
            self._pack_cache = json.loads(pack_path.read_text(encoding="utf-8"))
        return self._pack_cache

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "tarantino_fan_state.json"
        return self.plugin_dir.parent.parent / "data" / "tarantino_fan_state.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 1,
            "seen_item_ids": [],
            "seen_news_ids": [],
            "cycle_index": 0,
            "last_daily_drop_date": "",
            "last_anniversary_date": "",
            "last_alert_at": None,
            "active_event": None,
        }
        if not path.exists():
            return default_state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default_state)
                merged.update(raw)
                return merged
        except Exception as exc:
            logger.warning("Failed to read tarantino_fan state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    async def _fetch_optional_news(
        self, now_utc: datetime, settings: dict[str, Any]
    ) -> list[dict[str, Any]]:
        feeds = _clean_list(settings.get("news_feeds"), [])
        if not feeds:
            return []
        keywords = _clean_list(settings.get("news_keywords"), DEFAULT_NEWS_KEYWORDS)
        found: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            headers={"User-Agent": "ByteSloth-TarantinoFan/1.0"},
            follow_redirects=True,
        ) as client:
            for url in feeds[:5]:
                if not str(url).startswith(("http://", "https://")):
                    continue
                try:
                    resp = await client.get(url, timeout=HTTP_TIMEOUT)
                    resp.raise_for_status()
                    found.extend(parse_tarantino_rss(resp.text, keywords, now_utc=now_utc))
                except Exception as exc:
                    logger.debug("tarantino_fan RSS fetch failed (%s): %s", url, exc)
        return found

    async def _maybe_generate_llm_flavor(
        self, summary: str, film: str, fallback: str
    ) -> str:
        """Optional local LLM Tarantino-style flavor line via ByteSloth's ModelRouter."""
        try:
            from app.config import get_settings
            from app.core.model_router import ModelRouter

            router = ModelRouter(get_settings())
            res = await router.complete_structured(
                FlavorOutput,
                system_instruction=(
                    "Write one witty, clean, retro cinema-buff status line (<= 68 plain ASCII chars) "
                    "inspired by the given Quentin Tarantino reference. No quotes around the whole line."
                ),
                user_prompt=f"Film: {film}\nReference: {summary}",
                temperature=0.6,
                max_output_tokens=70,
            )
            if res is not None and res.parsed is not None:
                return sanitize_caption(res.parsed.caption, max_length=70)
        except Exception as exc:
            logger.debug("tarantino_fan optional LLM flavor skipped: %s", exc)
        return fallback

    def _build_event_context(
        self, event: dict[str, Any], now_utc: datetime
    ) -> PluginContext | None:
        if not event:
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        emotion = str(event.get("emotion") or "idle_coffee")
        emotion = LEGACY_SPRITE_ALIASES.get(emotion, emotion)
        badge = str(event.get("badge") or "QT CLUB")[:12]
        caption = sanitize_caption(str(event.get("caption") or ""), max_length=70)
        info_line = sanitize_caption(str(event.get("info_line") or ""), max_length=22)
        summary = str(event.get("summary") or caption)
        sig = str(event.get("event_signature") or "")
        return PluginContext(
            badge=badge,
            summary=summary,
            details=(
                f"{summary} MUST choose emotion='{emotion}'. "
                f"Keep caption punchy, faithful to the cinema reference, and <= 70 plain ASCII chars."
            ),
            preferred_emotion=emotion,
            info_line=info_line,
            event_signature=sig,
            fallback_captions=[caption] if caption else ["Cue the 35mm reel and spin some 70s vinyl."],
            stat_deltas={"morale": 6, "stress": -6, "curiosity": 1, "coziness": 1},
        )

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        today_str = now.strftime("%Y-%m-%d")
        pack = self._pack()
        state = self._load_state(settings)

        valid_sprites = set(self.manifest.sprites.keys())
        mood_outfits = settings.get("mood_outfits") if isinstance(settings.get("mood_outfits"), dict) else None
        cooldown_min = max(15.0, float(settings.get("cooldown_min", 180)))
        display_min = max(5.0, float(settings.get("event_display_minutes", 20)))
        enable_llm_flavor = bool(settings.get("enable_llm_flavor", False))

        # Keep showing an already active unexpired card without re-triggering
        active_ctx = self._build_event_context(state.get("active_event") or {}, now_utc)
        if active_ctx is not None:
            return active_ctx

        last_alert_dt = _parse_iso(state.get("last_alert_at"))
        cooldown_ok = (
            last_alert_dt is None
            or (now_utc - last_alert_dt).total_seconds() >= cooldown_min * 60.0
        )

        # 1. Special Anniversaries & Birthday (once per anniversary date)
        if bool(settings.get("enable_anniversaries", True)) and state.get("last_anniversary_date") != today_str:
            anniv = find_anniversary_for_date(pack, now)
            if anniv is not None:
                emotion = resolve_outfit_emotion(anniv.get("mood", "pulp_fiction"), mood_outfits, valid_sprites)
                caption = anniv["caption"]
                if enable_llm_flavor:
                    caption = await self._maybe_generate_llm_flavor(caption, anniv["title"], caption)
                state["last_anniversary_date"] = today_str
                state["last_alert_at"] = now_utc.isoformat()
                state["active_event"] = {
                    "type": "anniversary",
                    "badge": anniv.get("badge", "QT ANNIV"),
                    "emotion": emotion,
                    "caption": caption,
                    "info_line": anniv["info_line"],
                    "summary": f"Tarantino anniversary: {anniv['title']} ({anniv['age']}y) — {caption}",
                    "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                    "event_signature": f"qt:anniv:{anniv['id']}:{today_str}",
                }
                self._save_state(state, settings)
                return self._build_event_context(state["active_event"], now_utc)

        # 2. Optional Low-Noise RSS News Watch (strictly off unless enabled & feeds configured)
        if bool(settings.get("enable_news_watch", False)) and cooldown_ok:
            poll_sec = max(600, int(settings.get("news_poll_interval_sec", 21600)))
            should_poll_news = (
                self._last_news_poll_at is None
                or (now_utc - self._last_news_poll_at).total_seconds() >= poll_sec
            )
            if should_poll_news:
                self._last_news_poll_at = now_utc
                news_items = await self._fetch_optional_news(now_utc, settings)
                seen_news = list(state.get("seen_news_ids") or [])
                seen_news_set = set(seen_news)
                fresh_news = [n for n in news_items if n["id"] not in seen_news_set]
                if fresh_news:
                    top = fresh_news[0]
                    seen_news.append(top["id"])
                    state["seen_news_ids"] = seen_news[-MAX_SEEN_NEWS:]
                    state["last_alert_at"] = now_utc.isoformat()
                    emotion = resolve_outfit_emotion("director_qt", mood_outfits, valid_sprites)
                    caption = sanitize_caption(f"QT News: {top['title']}", max_length=70)
                    state["active_event"] = {
                        "type": "news",
                        "badge": "QT NEWS",
                        "emotion": emotion,
                        "caption": caption,
                        "info_line": "TARANTINO NEWS!",
                        "summary": f"Breaking Tarantino film news: {top['title']}",
                        "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                        "event_signature": f"qt:news:{top['id']}",
                    }
                    self._save_state(state, settings)
                    return self._build_event_context(state["active_event"], now_utc)

        # 3. Daily Curated Drop (zero-network Quote / Deep-Cut Trivia / Soundtrack Pick)
        if (
            bool(settings.get("daily_drop_enabled", True))
            and cooldown_ok
            and state.get("last_daily_drop_date") != today_str
        ):
            drop_mins = _hhmm_to_minutes(str(settings.get("daily_drop_time") or "18:00"))
            now_mins = now.hour * 60 + now.minute
            if drop_mins is not None and drop_mins <= now_mins < drop_mins + DAILY_WINDOW_MINUTES:
                kind, item, new_seen = pick_next_daily_item(
                    pack,
                    seen_ids=list(state.get("seen_item_ids") or []),
                    cycle_index=int(state.get("cycle_index", 0)),
                )
                emotion = resolve_outfit_emotion(item.get("mood", "pulp_fiction"), mood_outfits, valid_sprites)
                film = str(item.get("film") or "Tarantino")
                year = item.get("year")
                caption = sanitize_caption(str(item.get("text") or ""), max_length=70)
                if enable_llm_flavor:
                    caption = await self._maybe_generate_llm_flavor(caption, film, caption)

                badge_map = {"quote": "QT QUOTE", "trivia": "QT TRIVIA", "soundtrack": "QT VINYL"}
                if kind == "soundtrack":
                    info_raw = f"VINYL: {item.get('artist', film)[:14]}"
                else:
                    yr_part = f" ({year})" if year else ""
                    info_raw = f"{film[:15]}{yr_part}"

                state["seen_item_ids"] = new_seen
                state["cycle_index"] = int(state.get("cycle_index", 0)) + 1
                state["last_daily_drop_date"] = today_str
                state["last_alert_at"] = now_utc.isoformat()
                state["active_event"] = {
                    "type": kind,
                    "badge": badge_map.get(kind, "QT CLUB"),
                    "emotion": emotion,
                    "caption": caption,
                    "info_line": sanitize_caption(info_raw, max_length=22),
                    "summary": f"Tarantino {kind} ({film}, {year}): {caption}",
                    "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                    "event_signature": f"qt:{kind}:{item['id']}:{today_str}",
                }
                self._save_state(state, settings)
                return self._build_event_context(state["active_event"], now_utc)

        # Low-noise: stay completely quiet outside daily drop / anniversary / verified news
        return None

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="qt_idle_coffee",
                label="QT: Idle Coffee",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT CLUB",
                    summary="Cinema lounge chill: brewing diner coffee between 35mm reels.",
                    details="MUST choose emotion='idle_coffee'. Cozy hoodie coffee vibe.",
                    preferred_emotion="idle_coffee",
                    info_line="CINEMA LOUNGE",
                    fallback_captions=["Good coffee, slow reels, and zero filler. Classic diner energy."],
                ),
            ),
            Scenario(
                id="qt_pulp_fiction",
                label="QT: Pulp Fiction",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT QUOTE",
                    summary="Tarantino quote (Pulp Fiction, 1994): Royale with Cheese.",
                    details="MUST choose emotion='pulp_fiction'. Vincent Vega glowing briefcase energy.",
                    preferred_emotion="pulp_fiction",
                    info_line="Pulp Fiction (1994)",
                    fallback_captions=["What do they call a Quarter Pounder in Paris? Royale with Cheese."],
                ),
            ),
            Scenario(
                id="qt_kill_bill",
                label="QT: Kill Bill",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT VINYL",
                    summary="Tarantino soundtrack (Kill Bill Vol. 1, 2003): Tomoyasu Hotei - Battle Without Honor.",
                    details="MUST choose emotion='kill_bill'. The Bride yellow tracksuit katana vibe.",
                    preferred_emotion="kill_bill",
                    info_line="VINYL: Tomoyasu Hotei",
                    fallback_captions=["Boss-entry theme: Tomoyasu Hotei - Battle Without Honor (Kill Bill)."],
                ),
            ),
            Scenario(
                id="qt_reservoir_dogs",
                label="QT: Reservoir Dogs",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT TRIVIA",
                    summary="Tarantino trivia (Reservoir Dogs, 1992): Shot on a $1.2M budget in 35 days.",
                    details="MUST choose emotion='reservoir_dogs'. Strutting black suit & skinny tie vibe.",
                    preferred_emotion="reservoir_dogs",
                    info_line="Reservoir Dogs (1992)",
                    fallback_captions=["Let's go to work. Black suit, skinny tie, fresh diner coffee."],
                ),
            ),
            Scenario(
                id="qt_hollywood_1969",
                label="QT: Hollywood 1969",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="HOLLYWOOD",
                    summary="Once Upon a Time in Hollywood (2019): Cliff Booth cruising 1969 LA.",
                    details="MUST choose emotion='hollywood_1969'. Cliff Booth Hawaiian shirt & shades.",
                    preferred_emotion="hollywood_1969",
                    info_line="HOLLYWOOD 1969",
                    fallback_captions=["I try to stay cool like Cliff Booth fixing a roof antenna in '69."],
                ),
            ),
            Scenario(
                id="qt_inglourious",
                label="QT: Inglourious",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="BINGO!",
                    summary="Inglourious Basterds (2009): That's a bingo!",
                    details="MUST choose emotion='inglourious'. Tweed coat, mustache & clipboard energy.",
                    preferred_emotion="inglourious",
                    info_line="BASTERDS (2009)",
                    fallback_captions=["That's a bingo! Wait... you just say 'bingo' when tests pass."],
                ),
            ),
            Scenario(
                id="qt_django",
                label="QT: Django",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT QUOTE",
                    summary="Django Unchained (2012): The D is silent.",
                    details="MUST choose emotion='django'. Cowboy hat, shades & lasso western vibe.",
                    preferred_emotion="django",
                    info_line="Django Unchained",
                    fallback_captions=["The D is silent. My e-ink refresh is silent too."],
                ),
            ),
            Scenario(
                id="qt_jackie_brown",
                label="QT: Jackie Brown",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT VINYL",
                    summary="Jackie Brown (1997): Bobby Womack - Across 110th Street.",
                    details="MUST choose emotion='jackie_brown'. Flight attendant cap & cool composure.",
                    preferred_emotion="jackie_brown",
                    info_line="VINYL: Bobby Womack",
                    fallback_captions=["Airport walkway groove: Bobby Womack - Across 110th Street."],
                ),
            ),
            Scenario(
                id="qt_director_qt",
                label="QT: Director / QT",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="QT BDAY",
                    summary="Director QT on set with Red Apple cap and ByteSloth clapperboard.",
                    details="MUST choose emotion='director_qt'. Roll the 35mm film!",
                    preferred_emotion="director_qt",
                    info_line="TAKE 1 // BYTESLOTH",
                    fallback_captions=["Take 1, ByteSloth! Quiet on set, roll the 35mm film."],
                ),
            ),
        ]
