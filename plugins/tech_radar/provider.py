"""Breaking Tech & Security Radar plugin — high-signal 0-day & major AI release detector.

Stays completely quiet (`None`) during routine tech news and only wakes ByteSloth
when something genuinely industry-shaking occurs:
1. A drop-everything critical vulnerability / 0-day / RCE (e.g. Log4Shell-scale)
2. A major AI model release or breakthrough

Data sources (all free, zero API keys required):
- Hacker News Algolia front page (`hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30`)
- Official AI release RSS feeds (OpenAI News, Google AI Blog, Hugging Face Blog)
- Breaking security RSS (The Hacker News) + on-demand CISA KEV CVE cross-check
- Optional LLM importance triage (1-10) using ByteSloth's configured ModelRouter chain
"""

from __future__ import annotations

import asyncio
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

HN_FRONT_PAGE_URL = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30"
AI_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("Google AI", "https://blog.google/innovation-and-ai/technology/ai/rss/"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
)
SECURITY_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("The Hacker News", "https://feeds.feedburner.com/TheHackersNews"),
)
CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"

HTTP_TIMEOUT = 6.0
KEV_CACHE_TTL_HOURS = 6
MAX_SEEN_IDS = 150
MAX_RECENT_CANDIDATES = 12
MAX_ALERT_HISTORY = 15

CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.IGNORECASE)

DEFAULT_SECURITY_KEYWORDS = [
    "cve-",
    "0-day",
    "zero-day",
    "rce",
    "shell",
    "patch now",
    "actively exploited",
    "supply chain",
    "critical vulnerability",
]

DEFAULT_AI_KEYWORDS = [
    "gpt-",
    "claude",
    "gemini",
    "gemma",
    "llama",
    "qwen",
    "deepseek",
    "open weights",
    "openai",
    "anthropic",
    "release",
]

STRONG_AI_BRAND_TOKENS = (
    "gpt-",
    "claude",
    "gemini",
    "gemma",
    "llama",
    "qwen",
    "deepseek",
    "open weights",
    "openai",
    "anthropic",
    "mistral",
    "llm",
    "ai model",
    "frontier model",
    "o3",
    "o4",
)

MAJOR_RELEASE_MARKERS = (
    "introducing",
    "announcing",
    "release",
    "releasing",
    "launch",
    "open weights",
    "open-weights",
    "available now",
    "model",
    "gpt-",
    "claude",
    "gemini",
    "gemma",
    "llama",
    "qwen",
    "deepseek",
)

CRITICAL_SEC_BOOST_TOKENS = (
    "0-day",
    "zero-day",
    "rce",
    "remote code execution",
    "actively exploited",
    "patch now",
    "wormable",
    "unauthenticated",
    "supply chain",
    "4shell",
)


class TriageOutput(BaseModel):
    """Structured LLM importance triage output (strictly no defaults for Gemini API compatibility)."""

    score: int
    category: str
    short_headline: str
    reason: str


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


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


def _parse_any_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    dt = _parse_iso(s)
    if dt is not None:
        return dt
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def extract_cves(text: str) -> list[str]:
    """Extract unique uppercase CVE IDs (e.g. `CVE-2026-12345`) from text."""
    seen: list[str] = []
    for m in CVE_RE.findall(str(text or "")):
        up = m.upper()
        if up not in seen:
            seen.append(up)
    return seen


def _story_dedup_id(title: str, cves: list[str], hn_id: str = "") -> str:
    if cves:
        return f"cve:{cves[0]}"
    if hn_id:
        return f"hn:{hn_id}"
    norm = re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"story:{digest}"


def _clean_keywords(raw: Any, defaults: list[str]) -> list[str]:
    if isinstance(raw, str):
        items = [x.strip().lower() for x in re.split(r"[\r\n,]+", raw) if x.strip()]
        return items or list(defaults)
    if isinstance(raw, list):
        items = [str(x).strip().lower() for x in raw if str(x).strip()]
        return items or list(defaults)
    return list(defaults)


def _matches_keywords(text_low: str, keywords: list[str]) -> list[str]:
    return [kw for kw in keywords if kw and kw in text_low]


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_hn_hits(
    raw_json: Any,
    security_keywords: list[str],
    ai_keywords: list[str],
    min_points_security: int = 180,
    min_points_ai: int = 280,
) -> list[dict[str, Any]]:
    """Extract high-signal security and AI candidates from HN Algolia front_page response."""
    if not isinstance(raw_json, dict) or not isinstance(raw_json.get("hits"), list):
        return []

    candidates: list[dict[str, Any]] = []
    for hit in raw_json["hits"]:
        if not isinstance(hit, dict):
            continue
        title = str(hit.get("title") or "").strip()
        if not title:
            continue
        points = int(hit.get("points") or 0)
        comments = int(hit.get("num_comments") or 0)
        obj_id = str(hit.get("objectID") or "").strip()
        url = str(hit.get("url") or (f"https://news.ycombinator.com/item?id={obj_id}" if obj_id else ""))
        created_at = str(hit.get("created_at") or "")
        low = title.lower()

        sec_hits = _matches_keywords(low, security_keywords)
        ai_hits = _matches_keywords(low, ai_keywords)
        cves = extract_cves(title)

        category = ""
        matched: list[str] = []
        if (sec_hits or cves) and points >= int(min_points_security):
            category = "security"
            matched = sec_hits or cves
        elif ai_hits and points >= int(min_points_ai):
            # Guard against generic `"release"` matching non-AI software releases
            only_generic_release = set(ai_hits) <= {"release"}
            if not only_generic_release or any(tok in low for tok in STRONG_AI_BRAND_TOKENS):
                category = "ai"
                matched = ai_hits

        if not category:
            continue

        candidates.append(
            {
                "id": _story_dedup_id(title, cves, hn_id=obj_id),
                "category": category,
                "source": "Hacker News",
                "title": sanitize_caption(title, max_length=140),
                "url": url,
                "published_at": created_at,
                "hn_points": points,
                "hn_comments": comments,
                "cves": cves,
                "kev_verified": False,
                "matched_keywords": matched[:4],
                "official_ai_feed": False,
            }
        )

    return candidates


def parse_rss_feed(
    xml_text: str,
    source_name: str,
    category: str,
    keywords: list[str],
    now_utc: datetime | None = None,
    max_age_hours: float = 24.0,
) -> list[dict[str, Any]]:
    """Parse RSS 2.0 or Atom XML feed with pure stdlib ElementTree and filter to high-signal items."""
    if not xml_text or "<" not in xml_text:
        return []
    now = _to_utc(now_utc)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    entries: list[ET.Element] = []
    for elem in root.iter():
        lt = _local_tag(elem.tag)
        if lt in {"item", "entry"}:
            entries.append(elem)

    candidates: list[dict[str, Any]] = []
    for entry in entries[:30]:
        title = ""
        link = ""
        pub_raw = ""
        desc = ""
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
            elif ct in {"description", "summary"} and txt and not desc:
                desc = txt[:300]

        if not title:
            continue

        pub_dt = _parse_any_date(pub_raw)
        if pub_dt is not None and (now - pub_dt).total_seconds() > max_age_hours * 3600.0:
            continue

        low_title = title.lower()
        cves = extract_cves(f"{title} {desc}")

        if category == "security":
            matched = _matches_keywords(low_title, keywords)
            has_critical = any(tok in low_title for tok in CRITICAL_SEC_BOOST_TOKENS) or bool(cves)
            if not matched or not has_critical:
                continue
        else:
            matched = _matches_keywords(low_title, keywords)
            has_release_marker = any(tok in low_title for tok in MAJOR_RELEASE_MARKERS)
            has_brand = any(tok in low_title for tok in STRONG_AI_BRAND_TOKENS)
            if not matched or not has_release_marker or not has_brand:
                continue

        candidates.append(
            {
                "id": _story_dedup_id(title, cves),
                "category": category,
                "source": source_name,
                "title": sanitize_caption(title, max_length=140),
                "url": link,
                "published_at": pub_dt.isoformat() if pub_dt else now.isoformat(),
                "hn_points": 0,
                "hn_comments": 0,
                "cves": cves,
                "kev_verified": False,
                "matched_keywords": matched[:4],
                "official_ai_feed": category == "ai",
            }
        )

    return candidates


def parse_cisa_kev_cves(raw_json: Any) -> set[str]:
    """Extract uppercase CVE ID set from CISA KEV catalog JSON."""
    if not isinstance(raw_json, dict) or not isinstance(raw_json.get("vulnerabilities"), list):
        return set()
    out: set[str] = set()
    for item in raw_json["vulnerabilities"]:
        if isinstance(item, dict) and item.get("cveID"):
            out.add(str(item["cveID"]).strip().upper())
    return out


def compute_heuristic_score(
    candidate: dict[str, Any],
    min_points_security: int = 180,
    min_points_ai: int = 280,
) -> int:
    """Compute a conservative 1-10 importance score when LLM triage is disabled or offline."""
    cat = str(candidate.get("category") or "ai")
    title_low = str(candidate.get("title") or "").lower()
    pts = int(candidate.get("hn_points") or 0)
    comments = int(candidate.get("hn_comments") or 0)
    kev = bool(candidate.get("kev_verified", False))
    cves = candidate.get("cves") or []

    if cat == "security":
        score = 6
        if kev:
            score += 3
        if pts >= int(min_points_security * 1.6):
            score += 2
        elif pts >= int(min_points_security):
            score += 1
        if any(tok in title_low for tok in CRITICAL_SEC_BOOST_TOKENS):
            score += 1
        if cves and comments >= 120:
            score += 1
        return max(1, min(10, score))

    score = 6
    if pts >= int(min_points_ai * 1.6):
        score += 2
    elif pts >= int(min_points_ai):
        score += 1
    if candidate.get("official_ai_feed") and any(
        tok in title_low for tok in ("gpt-", "claude", "gemini", "gemma", "llama", "qwen", "deepseek", "open weights")
    ):
        score += 2
    if comments >= 200:
        score += 1
    return max(1, min(10, score))


class Plugin(BasePlugin):
    """High-signal Breaking Tech & Security Radar plugin for ByteSloth."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._last_poll_at: datetime | None = None
        self._kev_cache_at: datetime | None = None
        self._kev_cves: set[str] = set()

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "tech_radar_state.json"
        return self.plugin_dir.parent.parent / "data" / "tech_radar_state.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 1,
            "seen_ids": [],
            "last_checked_at": None,
            "last_alert_at": None,
            "active_event": None,
            "recent_candidates": [],
            "alert_history": [],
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
            logger.warning("Failed to read tech_radar state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    async def _fetch_cisa_kev(self, client: httpx.AsyncClient, now_utc: datetime) -> set[str]:
        """Fetch CISA KEV CVE set on demand only when a security candidate cites a CVE."""
        if (
            self._kev_cache_at is not None
            and (now_utc - self._kev_cache_at).total_seconds() < KEV_CACHE_TTL_HOURS * 3600
        ):
            return self._kev_cves
        try:
            resp = await client.get(CISA_KEV_URL, timeout=8.0)
            resp.raise_for_status()
            self._kev_cves = parse_cisa_kev_cves(resp.json())
            self._kev_cache_at = now_utc
        except Exception as exc:
            logger.debug("CISA KEV check skipped: %s", exc)
        return self._kev_cves

    async def _fetch_all_candidates(
        self, now_utc: datetime, settings: dict[str, Any]
    ) -> list[dict[str, Any]]:
        sec_kw = _clean_keywords(settings.get("security_keywords"), DEFAULT_SECURITY_KEYWORDS)
        ai_kw = _clean_keywords(settings.get("ai_keywords"), DEFAULT_AI_KEYWORDS)
        min_sec = int(settings.get("hn_min_points_security", 180))
        min_ai = int(settings.get("hn_min_points_ai", 280))

        candidates: list[dict[str, Any]] = []

        async with httpx.AsyncClient(
            headers={"User-Agent": "ByteSloth-TechRadar/1.0"},
            follow_redirects=True,
        ) as client:
            async def _get_hn():
                resp = await client.get(HN_FRONT_PAGE_URL, timeout=HTTP_TIMEOUT)
                resp.raise_for_status()
                return parse_hn_hits(resp.json(), sec_kw, ai_kw, min_sec, min_ai)

            async def _get_rss(name: str, url: str, cat: str, kws: list[str]):
                resp = await client.get(url, timeout=HTTP_TIMEOUT)
                resp.raise_for_status()
                return parse_rss_feed(resp.text, name, cat, kws, now_utc=now_utc)

            tasks = [_get_hn()]
            for name, url in AI_RSS_FEEDS:
                tasks.append(_get_rss(name, url, "ai", ai_kw))
            for name, url in SECURITY_RSS_FEEDS:
                tasks.append(_get_rss(name, url, "security", sec_kw))

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, list):
                    candidates.extend(res)

            # Deduplicate candidates across HN + RSS (prefer higher HN points)
            dedup: dict[str, dict[str, Any]] = {}
            for cand in candidates:
                cid = cand["id"]
                existing = dedup.get(cid)
                if existing is None or cand["hn_points"] > existing["hn_points"]:
                    dedup[cid] = cand
            merged = list(dedup.values())

            # Optional secondary CISA KEV cross-check ONLY when a security headline mentions a CVE
            sec_with_cves = [c for c in merged if c["category"] == "security" and c["cves"]]
            if sec_with_cves:
                kev_set = await self._fetch_cisa_kev(client, now_utc)
                for c in sec_with_cves:
                    if any(cve in kev_set for cve in c["cves"]):
                        c["kev_verified"] = True

        return merged

    async def _triage_candidate_llm(
        self, candidate: dict[str, Any], settings: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Ask ByteSloth's existing ModelRouter chain (Ollama/Gemini/OpenRouter) to rate 1-10."""
        try:
            from app.config import get_settings
            from app.core.model_router import ModelRouter

            router = ModelRouter(get_settings())
            sys_prompt = (
                "You are a ruthless signal-to-noise tech & cybersecurity editor for a tiny e-ink desk pet. "
                "Rate how genuinely historic/urgent this single breaking headline is from 1 to 10:\n"
                "- 1-5: Routine news, minor library update, opinion piece, normal blog post (IGNORE)\n"
                "- 6-7: Interesting industry news, normal vulnerability, minor model point update (SKIP)\n"
                "- 8-9: Major flagship AI model launch (GPT-5, Claude 4/5, Gemini 3, DeepSeek-R2, Llama 4, Qwen 3) "
                "OR widespread critical RCE/0-day/supply-chain vulnerability everyone must patch urgently\n"
                "- 10: Historic industry-wide shockwave (Log4Shell / Heartbleed / AGI breakthrough)\n"
                "Set category strictly to 'security' or 'ai'. Keep short_headline <= 55 plain ASCII chars."
            )
            user_prompt = (
                f"Source: {candidate['source']}\n"
                f"Category hint: {candidate['category']}\n"
                f"Headline: {candidate['title']}\n"
                f"HN Points: {candidate['hn_points']}, Comments: {candidate['hn_comments']}\n"
                f"CVEs: {', '.join(candidate['cves']) or 'none'}, CISA KEV: {candidate['kev_verified']}"
            )
            completion = await router.complete_structured(
                TriageOutput,
                system_instruction=sys_prompt,
                user_prompt=user_prompt,
                temperature=0.2,
                max_output_tokens=140,
            )
            if completion is None or completion.parsed is None:
                return None
            out: TriageOutput = completion.parsed
            score = max(1, min(10, int(out.score)))
            cat = "security" if str(out.category).strip().lower() == "security" else "ai"
            return {
                "score": score,
                "category": cat,
                "short_headline": sanitize_caption(out.short_headline or candidate["title"], max_length=60),
                "reason": sanitize_caption(out.reason or "", max_length=120),
                "triaged_by": f"{completion.provider_name} [{completion.model}]",
            }
        except Exception as exc:
            logger.debug("LLM triage unavailable, falling back to heuristic score: %s", exc)
            return None

    async def _evaluate_feeds(
        self, now_utc: datetime, settings: dict[str, Any], state: dict[str, Any]
    ) -> bool:
        """Poll feeds, score top unseen candidates, and arm active_event only on >= llm_min_score."""
        min_sec = int(settings.get("hn_min_points_security", 180))
        min_ai = int(settings.get("hn_min_points_ai", 280))
        use_llm = bool(settings.get("use_llm_triage", True))
        min_score = max(1, min(10, int(settings.get("llm_min_score", 8))))
        cooldown_min = max(10.0, float(settings.get("cooldown_min", 120)))
        display_min = max(5.0, float(settings.get("event_display_minutes", 20)))
        max_alerts = max(1, int(settings.get("max_alerts_per_cycle", 1)))

        candidates = await self._fetch_all_candidates(now_utc, settings)
        state["last_checked_at"] = now_utc.isoformat()
        self._last_poll_at = now_utc

        if not candidates:
            return True

        for c in candidates:
            c["heuristic_score"] = compute_heuristic_score(c, min_sec, min_ai)

        candidates.sort(
            key=lambda c: (
                1 if c.get("kev_verified") else 0,
                int(c.get("heuristic_score", 0)),
                int(c.get("hn_points", 0)),
            ),
            reverse=True,
        )

        seen_ids: list[str] = list(state.get("seen_ids") or [])
        seen_set = set(seen_ids)
        unseen = [c for c in candidates if c["id"] not in seen_set]

        # Triage only top 3 unseen candidates to stay super light on Pi & LLM quota
        triaged_winners: list[dict[str, Any]] = []
        for cand in unseen[:3]:
            if use_llm:
                llm_res = await self._triage_candidate_llm(cand, settings)
            else:
                llm_res = None

            if llm_res is not None:
                cand["score"] = llm_res["score"]
                cand["category"] = llm_res["category"]
                cand["short_headline"] = llm_res["short_headline"]
                cand["triage_reason"] = llm_res["reason"]
                cand["triaged_by"] = llm_res["triaged_by"]
            else:
                cand["score"] = cand["heuristic_score"]
                cand["short_headline"] = sanitize_caption(cand["title"], max_length=60)
                cand["triage_reason"] = (
                    "CISA KEV actively exploited CVE"
                    if cand.get("kev_verified")
                    else f"{cand['source']} high-signal match"
                )
                cand["triaged_by"] = "heuristic"

            cand["evaluated_at"] = now_utc.isoformat()
            seen_ids.append(cand["id"])
            if cand["score"] >= min_score:
                triaged_winners.append(cand)

        # Keep recent candidate snapshot for the Tech Radar custom UI tab
        recent_map: dict[str, dict[str, Any]] = {
            r["id"]: r for r in (state.get("recent_candidates") or []) if isinstance(r, dict) and r.get("id")
        }
        for c in candidates[:MAX_RECENT_CANDIDATES]:
            if "score" not in c:
                c["score"] = c["heuristic_score"]
                c["short_headline"] = sanitize_caption(c["title"], max_length=60)
                c["triage_reason"] = f"{c['source']} candidate"
                c["triaged_by"] = "heuristic"
            recent_map[c["id"]] = c
        recent_sorted = sorted(
            recent_map.values(),
            key=lambda x: (int(x.get("score", 0)), int(x.get("hn_points", 0)), str(x.get("published_at", ""))),
            reverse=True,
        )[:MAX_RECENT_CANDIDATES]
        state["recent_candidates"] = recent_sorted
        state["seen_ids"] = seen_ids[-MAX_SEEN_IDS:]

        if triaged_winners:
            last_alert_dt = _parse_iso(state.get("last_alert_at"))
            cooldown_ok = (
                last_alert_dt is None
                or (now_utc - last_alert_dt).total_seconds() >= cooldown_min * 60.0
            )
            if cooldown_ok:
                triaged_winners.sort(
                    key=lambda c: (1 if c.get("kev_verified") else 0, int(c["score"]), int(c["hn_points"])),
                    reverse=True,
                )
                winner = triaged_winners[:max_alerts][0]
                state["last_alert_at"] = now_utc.isoformat()
                event = {
                    "id": winner["id"],
                    "category": winner["category"],
                    "source": winner["source"],
                    "title": winner["title"],
                    "short_headline": winner["short_headline"],
                    "url": winner.get("url", ""),
                    "score": int(winner["score"]),
                    "hn_points": int(winner.get("hn_points", 0)),
                    "cves": winner.get("cves") or [],
                    "kev_verified": bool(winner.get("kev_verified", False)),
                    "triage_reason": winner.get("triage_reason", ""),
                    "triaged_by": winner.get("triaged_by", "heuristic"),
                    "created_at": now_utc.isoformat(),
                    "expires_at": (now_utc + timedelta(minutes=display_min)).isoformat(),
                    "acknowledged": False,
                    "event_signature": f"tech:{winner['category']}:{winner['id']}",
                }
                state["active_event"] = event
                hist = [event] + [h for h in (state.get("alert_history") or []) if h.get("id") != event["id"]]
                state["alert_history"] = hist[:MAX_ALERT_HISTORY]

        return True

    def _build_event_context(self, event: dict[str, Any], now_utc: datetime) -> PluginContext | None:
        if not event or event.get("acknowledged"):
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        cat = str(event.get("category") or "ai")
        headline = sanitize_caption(str(event.get("short_headline") or event.get("title") or "Breaking tech news"), max_length=60)
        score = int(event.get("score", 8))
        pts = int(event.get("hn_points", 0))
        cves = event.get("cves") or []
        kev = bool(event.get("kev_verified", False))
        sig = str(event.get("event_signature") or "")

        if cat == "security":
            badge = "0-DAY!" if kev or "0-day" in headline.lower() or "zero-day" in headline.lower() else "CVE ALERT"
            emotion = "zero_day_alarm"
            if cves:
                info_raw = f"{cves[0]} {'KEV' if kev else f'{score}/10'}"
            elif pts > 0:
                info_raw = f"SEC HN:{pts}p {score}/10"
            else:
                info_raw = f"CRITICAL SEC {score}/10"
            fallbacks = [
                sanitize_caption(f"PATCH ALERT: {headline}", max_length=70),
                sanitize_caption(f"0-day radar ({score}/10): {headline}", max_length=70),
            ]
        else:
            badge = "AI DROP"
            emotion = "ai_breakthrough"
            if pts > 0:
                info_raw = f"AI HN:{pts}p {score}/10"
            else:
                src_short = str(event.get("source") or "AI")[:8].upper()
                info_raw = f"{src_short} NEW {score}/10"
            fallbacks = [
                sanitize_caption(f"BIG AI DROP: {headline}", max_length=70),
                sanitize_caption(f"New AI release ({score}/10): {headline}", max_length=70),
            ]

        return PluginContext(
            badge=badge,
            summary=(
                f"Breaking {cat.upper()} alert (score {score}/10 from {event.get('source', 'feed')}): "
                f"{event.get('title', headline)}"
            ),
            details=(
                f"High-signal breaking tech story: category={cat}, score={score}/10, "
                f"source={event.get('source')}, hn_points={pts}, cves={', '.join(cves) or 'none'}, "
                f"cisa_kev={kev}, headline={event.get('title')}. "
                "React sharply and concisely in <= 70 plain ASCII chars."
            ),
            preferred_emotion=emotion,
            info_line=sanitize_caption(info_raw, max_length=22),
            event_signature=sig,
            ambient_data={
                "tech_radar_category": cat,
                "tech_radar_score": score,
                "tech_radar_kev": kev,
            },
            fallback_captions=fallbacks,
        )

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        poll_interval_sec = max(120, int(settings.get("poll_interval_sec", 1800)))
        state = self._load_state(settings)

        should_poll = (
            self._last_poll_at is None
            or (now_utc - self._last_poll_at).total_seconds() >= poll_interval_sec
        )
        if should_poll:
            try:
                if await self._evaluate_feeds(now_utc, settings, state):
                    self._save_state(state, settings)
            except Exception as exc:
                logger.warning("tech_radar poll error (graceful fallback): %s", exc)

        # Stay completely quiet (`None`) unless a genuine high-signal alert is active!
        return self._build_event_context(state.get("active_event") or {}, now_utc)

    # ---- Embedded Custom Page UI (`ui/index.html`) & Action Bridge ----

    @staticmethod
    def _format_ago(ts_iso: str | None, now_utc: datetime) -> str:
        dt = _parse_iso(ts_iso)
        if dt is None:
            return "never"
        secs = max(0, int((now_utc - dt).total_seconds()))
        if secs < 60:
            return f"{secs}s ago"
        mins = secs // 60
        if mins < 60:
            return f"{mins}m ago"
        return f"{mins // 60}h {mins % 60}m ago"

    def get_ui_state(self, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        active = state.get("active_event")
        active_live = None
        if isinstance(active, dict) and not active.get("acknowledged"):
            exp = _parse_iso(active.get("expires_at"))
            if exp and now_utc < exp:
                active_live = active

        recent = state.get("recent_candidates") or []
        history = state.get("alert_history") or []
        seen_set = set(state.get("seen_ids") or [])
        min_score = int(settings.get("llm_min_score", 8))

        if active_live:
            cat = str(active_live.get("category") or "ai").upper()
            status_text = f"ACTIVE {cat} ALERT ({active_live.get('score', min_score)}/10)"
            status_tone = "warn"
            badge = "!1"
        else:
            status_text = f"Quiet · Signal Bar >= {min_score}/10"
            status_tone = "ok"
            badge = str(len(history)) if history else "0"

        return {
            "badge": badge,
            "status_text": status_text,
            "status_tone": status_tone,
            "meta": [
                {"label": "Poll", "value": f"{int(settings.get('poll_interval_sec', 1800)) // 60}m"},
                {"label": "Cooldown", "value": f"{int(settings.get('cooldown_min', 120))}m"},
                {"label": "HN Sec / AI", "value": f"{int(settings.get('hn_min_points_security', 180))} / {int(settings.get('hn_min_points_ai', 280))} pts"},
                {"label": "LLM Triage", "value": f"ON (>={min_score}/10)" if settings.get("use_llm_triage", True) else "Heuristic"},
                {"label": "Last Scan", "value": self._format_ago(state.get("last_checked_at"), now_utc)},
            ],
            "custom_data": {
                "active_event": active_live,
                "min_score": min_score,
                "recent_candidates": [
                    {**c, "is_seen": c.get("id") in seen_set} for c in recent
                ],
                "alert_history": history,
            },
        }

    def handle_action(
        self,
        action: str,
        payload: dict[str, Any],
        now: datetime,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        now_utc = _to_utc(now)
        state = self._load_state(settings)

        if action == "dismiss":
            ev = state.get("active_event")
            if isinstance(ev, dict):
                ev["acknowledged"] = True
                self._save_state(state, settings)
            msg = "Breaking tech alert dismissed"
        elif action == "mark_seen":
            sid = str(payload.get("story_id") or "").strip()
            if sid:
                seen = list(state.get("seen_ids") or [])
                if sid not in seen:
                    seen.append(sid)
                state["seen_ids"] = seen[-MAX_SEEN_IDS:]
                ev = state.get("active_event")
                if isinstance(ev, dict) and ev.get("id") == sid:
                    ev["acknowledged"] = True
                self._save_state(state, settings)
            msg = "Story marked as seen"
        elif action == "clear_cooldown":
            state["last_alert_at"] = None
            self._last_poll_at = None
            self._save_state(state, settings)
            msg = "Cooldown cleared; next poll will re-check feeds"
        else:
            raise ValueError(f"Unknown tech_radar action: {action!r}")

        return {
            "message": msg,
            "view": self.get_ui_state(now_utc, settings),
        }

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="tech_zero_day",
                label="Tech: Critical 0-Day!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="0-DAY!",
                    summary="Breaking SECURITY alert (score 10/10 from Hacker News): Critical unauthenticated RCE CVE-2026-9001 actively exploited.",
                    details="Drop-everything zero-day RCE verified in CISA KEV (480 HN points).",
                    preferred_emotion="zero_day_alarm",
                    info_line="CVE-2026-9001 KEV",
                    fallback_captions=["PATCH NOW! CVE-2026-9001 RCE actively exploited (KEV)!"],
                ),
            ),
            Scenario(
                id="tech_ai_drop",
                label="Tech: Major AI Release",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="AI DROP",
                    summary="Breaking AI alert (score 9/10 from Hacker News): Open weights frontier model released with 620 HN points.",
                    details="Major AI model breakthrough trending across Hacker News and official blogs.",
                    preferred_emotion="ai_breakthrough",
                    info_line="AI HN:620p 9/10",
                    fallback_captions=["HUGE AI DROP! New open-weights frontier model just landed!"],
                ),
            ),
            Scenario(
                id="tech_patch_done",
                label="Tech: Patched & Safe",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="PATCHED",
                    summary="Emergency patch applied; home stack safe from today's critical CVE.",
                    details="Relieved cyber-sloth after patching.",
                    preferred_emotion="patch_tuesday",
                    info_line="PATCHED · ALL GOOD",
                    fallback_captions=["Patched in record time! Back to coffee and chill."],
                ),
            ),
        ]
