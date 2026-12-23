"""DirectChatStore (rotating JSONL + overlay state) and DirectChatService (LLM + offline fallback)."""

from __future__ import annotations

import copy
import importlib.util
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from app.core.persistence import append_jsonl_line, atomic_write_json, atomic_write_text
from app.models import sanitize_caption


def _load_channels_module():
    mod_name = "bytesloth_plugin_direct_chat_channels"
    mod = sys.modules.get(mod_name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(
        mod_name, Path(__file__).resolve().parent / "channels.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_channels = _load_channels_module()
IncomingMessage = _channels.IncomingMessage
OutgoingReply = _channels.OutgoingReply

logger = logging.getLogger(__name__)

VALID_CHAT_MOODS: tuple[str, ...] = ("chatting", "listening", "thinking", "grateful")
CHAT_LLM_TIMEOUT_SEC = 12.0


def _sanitize_chat_text(text: str, max_length: int = 360) -> str:
    """Normalize Telegram/Web chat copy while preserving Unicode emojis."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "..."
    if len(cleaned) > max_length:
        truncated = cleaned[: max_length - 3].rstrip(" ,;:-")
        return f"{truncated}..."
    return cleaned


def _format_eink_info_line(source: str, raw_message: str, max_length: int = 22) -> str:
    """Format an ASCII-safe e-ink header line, falling back to `[EMOJI]` for emoji-only messages."""
    prefix = "TG" if source == "telegram" else "YOU"
    ascii_raw = (raw_message or "").encode("ascii", "ignore").decode("ascii")
    ascii_raw = re.sub(r"[\x00-\x1f\x7f]+", " ", ascii_raw)
    ascii_raw = re.sub(r"\s+", " ", ascii_raw).strip()
    if not ascii_raw:
        return sanitize_caption(f"{prefix}: [EMOJI]", max_length=max_length)
    return sanitize_caption(f"{prefix}: {ascii_raw}", max_length=max_length)


DIRECT_CHAT_SYSTEM_PROMPT = """You are ByteSloth, a chill, dryly witty desk-companion sloth living in a small e-ink frame on your owner's desk.
You are replying directly to a message from your owner.

Rules:
1. Strictly English only.
2. `reply` — Sound genuinely natural and organic, like a real friend texting back, NEVER like an AI assistant, telemetry bot, or RPG status sheet:
   - Match the user's length, mood, and energy: quick check-ins or emojis get short effortless replies; real questions get grounded answers; banter gets dry, cozy wit.
   - NEVER quote raw snake_case IDs, plugin/sprite identifiers, or internal jargon (no `'caffeine_zen'`, `swedish_fika`, `direct_chat`, `Autonomous Soul`, `vitals dump`, `all systems nominal`, `uptime`). Talk about your coffee, hoodie, or mood in plain everyday words only when it fits naturally.
   - NEVER dump vital scores, percentages, or mood stats unless the user explicitly asks for them — let your current state color your tone instead.
   - Avoid stock AI clichés ("No drama, just vibes", "All systems nominal", "Still compiling", "How can I assist?"), markdown headers/bullets, and metadata wrappers.
   - Keep `reply` concise and natural (usually 1-2 sentences, <= 300 chars; 0-1 fitting emoji only when natural — never force emojis and never use a turtle emoji for a sloth).
3. `eink_reply`: ultra-crisp short version strictly <= 70 plain ASCII characters (no emojis) for the tiny 250x122 e-ink screen.
4. `mood`: choose strictly one of `chatting`, `listening`, `thinking`, `grateful`:
   - `grateful` for compliments, praise, love, or thank-yous
   - `thinking` for questions, ideas, suggestions, bug reports, or plugin/feature requests
   - `listening` for status updates, remarks about how you look/feel, or venting
   - `chatting` for casual greetings, jokes, and playful banter
5. `sprite`: PREFER choosing a matching themed `plugin:sprite_id` from the Optional Shared Sprite Pool below whenever the user's message or recent topic connects to a film, sword/katana, sports team, transit, coffee/fika, hobby, or character outfit (e.g. `tarantino_fan:kill_bill`, `tarantino_fan:pulp_fiction`, `tarantino_fan:director_qt`, `fc_barcelona:celebrating`, `stockholm_transit:bus_driver`). Only fall back to the 4 generic chat sprites (`chatting`, `listening`, `thinking`, `grateful`) for plain small talk when no themed outfit fits.
6. `memory_note`: short memorable takeaway (<= 140 ASCII chars) if the user shared a preference, fact, or inside joke; otherwise empty string "".
7. `feedback_signal`: concise evolution signal (<= 160 ASCII chars) if the user gave feedback on your behavior, outfits, sprites, or plugins (e.g. "User loves Tarantino outfits", "User wants less frequent fika"); otherwise empty string "".
"""


class ChatReplyOutput(BaseModel):
    """Structured LLM reply schema (zero defaults for Gemini Structured Outputs compatibility)."""

    reply: str
    eink_reply: str
    mood: Literal["chatting", "listening", "thinking", "grateful"]
    sprite: str
    memory_note: str
    feedback_signal: str


class ChatTurnRecord(BaseModel):
    """Single persisted direct-chat dialog turn stored in `./data/direct_chat_history.jsonl`."""

    id: str
    timestamp: str
    source: str
    sender_id: str = "admin"
    user_message: str
    reply: str
    eink_reply: str
    mood: str = "chatting"
    sprite: str = ""
    memory_note: str = ""
    feedback_signal: str = ""
    offline_queued: bool = False
    used_llm: bool = False
    provider_name: str = ""
    model: str = ""
    context_plugin: str = ""
    context_emotion: str = ""
    state_before: dict[str, Any] = {}
    state_after: dict[str, Any] = {}


_CHAT_TOPIC_HINTS: dict[str, tuple[str, ...]] = {
    "sword": ("kill_bill", "katana", "tarantino"),
    "swords": ("kill_bill", "katana", "tarantino"),
    "samurai": ("kill_bill", "katana", "tarantino"),
    "katana": ("kill_bill", "tarantino"),
    "bride": ("kill_bill", "tarantino"),
    "butch": ("pulp_fiction", "tarantino"),
    "vincent": ("pulp_fiction", "tarantino"),
    "royale": ("pulp_fiction", "tarantino"),
    "briefcase": ("pulp_fiction", "tarantino"),
    "tarantino": ("tarantino_fan", "director_qt", "pulp_fiction", "kill_bill"),
    "quentin": ("tarantino_fan", "director_qt"),
    "movie": ("tarantino_fan", "director_qt"),
    "movies": ("tarantino_fan", "director_qt"),
    "cinema": ("tarantino_fan", "director_qt"),
    "cowboy": ("django", "tarantino_fan"),
    "western": ("django", "tarantino_fan"),
    "hollywood": ("hollywood_1969", "tarantino_fan"),
    "basterds": ("inglourious", "tarantino_fan"),
    "jackie": ("jackie_brown", "tarantino_fan"),
    "reservoir": ("reservoir_dogs", "tarantino_fan"),
    "barca": ("fc_barcelona", "celebrating"),
    "barcelona": ("fc_barcelona", "celebrating"),
    "madrid": ("fc_barcelona", "nervous"),
    "football": ("fc_barcelona",),
    "fika": ("swedish_fika", "fika_cozy", "coffee"),
    "coffee": ("coffee", "idle_coffee", "swedish_fika"),
    "bus": ("stockholm_transit", "bus_driver"),
    "ferry": ("stockholm_transit", "ferry_pirate", "captain_wheel"),
    "pirate": ("ferry_pirate", "stockholm_transit"),
    "guitar": ("daily_hobbies", "guitar_jam"),
    "game": ("daily_hobbies", "console_gaming"),
    "workout": ("daily_hobbies", "workout_sweat"),
    "vinyl": ("weekend_dj", "dj_scratch"),
    "space": ("iss_overhead", "stargazing"),
    "aurora": ("solar_flare", "aurora_watch"),
}


def _fallback_rank_sprites(
    sprite_registry: Any, query_text: str, limit: int = 24, rotation_seed: int = 0
) -> list[Any]:
    """Self-contained relevance + rotated fallback scorer when running on older core without `rank_sprites`."""
    pool = [
        e
        for e in sprite_registry.list_sprites()
        if e.namespace != "direct_chat" and e.sprite_id != "sleep"
    ]
    if not pool:
        return []

    low_q = (query_text or "").lower().replace("-", " ").replace("_", " ")
    raw_words = {w for w in re.findall(r"[a-z0-9_]+", low_q) if len(w) >= 3}
    tokens = set(raw_words)
    for w in raw_words:
        for syn in _CHAT_TOPIC_HINTS.get(w, ()):
            tokens.add(syn)
            for part in syn.split("_"):
                if len(part) >= 3:
                    tokens.add(part)

    scored: list[tuple[int, Any]] = []
    for e in pool:
        sc = 0
        phrase = e.sprite_id.replace("_", " ").lower()
        if len(phrase) >= 4 and phrase in low_q:
            sc += 18
        if e.sprite_id.lower() in tokens:
            sc += 14
        if e.namespace.lower() in tokens:
            sc += 9
        sid_parts = {p for p in e.sprite_id.lower().split("_") if len(p) >= 3}
        desc_words = {w for w in re.findall(r"[a-z0-9]+", (e.description or "").lower()) if len(w) >= 3}
        sc += 6 * len(tokens & sid_parts)
        sc += 5 * len(tokens & set(e.moods))
        sc += 5 * len(tokens & set(e.tags))
        sc += 3 * len(tokens & desc_words)
        if sc > 0:
            scored.append((sc, e))

    scored.sort(key=lambda pair: (-pair[0], pair[1].qualified_id))
    selected: list[Any] = []
    seen_q: set[str] = set()
    for _, e in scored[: max(8, int(limit * 0.75))]:
        selected.append(e)
        seen_q.add(e.qualified_id)

    by_ns: dict[str, list[Any]] = {}
    for e in sorted(pool, key=lambda x: (x.namespace, x.sprite_id)):
        if e.qualified_id not in seen_q:
            by_ns.setdefault(e.namespace, []).append(e)
    ns_keys = sorted(by_ns.keys())
    if ns_keys:
        shift = abs(int(rotation_seed)) % len(ns_keys)
        ns_keys = ns_keys[shift:] + ns_keys[:shift]
        idx = 0
        while len(selected) < limit:
            added = False
            for ns in ns_keys:
                bucket = by_ns[ns]
                if idx < len(bucket):
                    cand = bucket[(idx + abs(int(rotation_seed))) % len(bucket)]
                    if cand.qualified_id not in seen_q:
                        selected.append(cand)
                        seen_q.add(cand.qualified_id)
                        added = True
                        if len(selected) >= limit:
                            break
            if not added:
                break
            idx += 1
    return selected[:limit]


def _format_shared_sprites_for_chat(
    sprite_registry: Any,
    query_text: str = "",
    limit: int = 24,
    rotation_seed: int = 0,
) -> str:
    """Build a relevance-ranked list of cross-plugin sprites from SpriteRegistry for chat outfit switching."""
    if sprite_registry is None:
        return ""
    if hasattr(sprite_registry, "rank_sprites"):
        selected = sprite_registry.rank_sprites(
            query_text=query_text,
            exclude_namespaces={"direct_chat"},
            exclude_sprite_ids={"sleep"},
            limit=limit,
            rotation_seed=rotation_seed,
        )
    else:
        selected = _fallback_rank_sprites(
            sprite_registry, query_text=query_text, limit=limit, rotation_seed=rotation_seed
        )
    if not selected:
        return ""

    lines = [
        f"  - `{e.qualified_id}`: {(e.description or ','.join(e.moods[:3]) or e.sprite_id)[:68]}"
        for e in selected
    ]
    return (
        "\nOptional Shared Sprite Pool (PREFER setting `sprite` to the best matching `plugin:sprite_id` below to wear that outfit on e-ink!):\n"
        + "\n".join(lines)
        + "\n"
    )


def match_shared_sprite_from_message(message: str, sprite_registry: Any) -> str:
    """Offline deterministic matcher: detect explicit outfit/topic requests from the shared pool."""
    if sprite_registry is None or not message:
        return ""
    if hasattr(sprite_registry, "score_sprite"):
        best_qid = ""
        best_score = 0
        for entry in sprite_registry.list_sprites():
            if entry.namespace == "direct_chat" or entry.sprite_id == "sleep":
                continue
            sc = int(sprite_registry.score_sprite(entry, message))
            if sc > best_score:
                best_score = sc
                best_qid = entry.qualified_id
        return best_qid if best_score >= 9 else ""

    ranked = _fallback_rank_sprites(sprite_registry, query_text=message, limit=1)
    if not ranked:
        return ""
    # Confirm an actual keyword hit (not arbitrary fallback)
    low = message.lower().replace("-", " ").replace("_", " ")
    top = ranked[0]
    phrase = top.sprite_id.replace("_", " ").lower()
    if (len(phrase) >= 4 and phrase in low) or any(
        w in low for w, syns in _CHAT_TOPIC_HINTS.items() if top.sprite_id in syns or top.namespace in syns
    ):
        return top.qualified_id
    return ""


def _time_of_day_bucket(hour: int) -> str:
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "night"


def _compute_evolution_stage(soul: Any = None, applied_proposals: int = 0) -> str:
    """Derive a compact human-readable evolution stage label purely from in-memory Soul state."""
    if soul is None or not hasattr(soul, "identity"):
        return "stage_1_hatchling"
    ident = soul.identity
    days = int(getattr(ident, "days_alive", 0) or 0)
    thoughts = int(getattr(ident, "total_thoughts", 0) or 0)
    score = days + (thoughts // 20) + (int(applied_proposals) * 5)
    if score >= 60:
        return "stage_4_cyber_sage"
    if score >= 25:
        return "stage_3_seasoned_sloth"
    if score >= 7:
        return "stage_2_curious_companion"
    return "stage_1_hatchling"


def capture_state_snapshot(
    *,
    live_state: dict[str, Any] | None = None,
    soul: Any = None,
    model_router: Any = None,
    recent_plugins_active: list[str] | None = None,
    last_event: dict[str, Any] | None = None,
    applied_proposals: int = 0,
    now_local: datetime | None = None,
) -> dict[str, Any]:
    """Capture an immutable point-in-time snapshot purely from in-memory state (zero I/O / network)."""
    now = now_local or datetime.now(timezone.utc)
    state = live_state or {}
    ambient = state.get("ambient") if isinstance(state.get("ambient"), dict) else {}

    active_plugin = str(state.get("plugin_id") or "core_hoodie")
    mood = str(state.get("emotion") or "idle")
    display_text = str(state.get("caption") or "")
    badge = str(state.get("badge") or "")

    # Pure in-memory LLM host & network mode check (never triggers network calls)
    llm_online = False
    if model_router is not None:
        try:
            active_prov = model_router.get_active_provider()
            llm_online = active_prov is not None and not model_router.is_in_cooldown(active_prov.id)
        except Exception:
            llm_online = False

    amb_online = ambient.get("online")
    if amb_online is False:
        network_mode = "offline"
    elif llm_online:
        network_mode = "online"
    else:
        network_mode = "local_only" if amb_online is True else "offline"

    ev_src = last_event or {}
    last_event_snap = {
        "plugin": str(ev_src.get("plugin") or active_plugin),
        "type": str(ev_src.get("type") or state.get("last_trigger") or "scheduled"),
        "header": str(ev_src.get("header") or badge or state.get("info_line") or ""),
        "summary": str(ev_src.get("summary") or state.get("summary") or ""),
        "emitted_at": str(ev_src.get("emitted_at") or state.get("emitted_at") or now.isoformat(timespec="seconds")),
    }

    recent_list: list[str] = []
    seen_p: set[str] = set()
    for pid in (recent_plugins_active or [active_plugin]):
        clean_p = str(pid or "").strip()
        if clean_p and clean_p not in seen_p:
            seen_p.add(clean_p)
            recent_list.append(clean_p)
        if len(recent_list) >= 8:
            break

    snapshot: dict[str, Any] = {
        "timestamp": now.isoformat(timespec="seconds"),
        "day_of_week": now.strftime("%A"),
        "time_of_day": _time_of_day_bucket(now.hour),
        "evolution_stage": _compute_evolution_stage(soul, applied_proposals=applied_proposals),
        "mood": mood,
        "outfit_or_sprite": f"{active_plugin}/{mood}",
        "active_plugin": active_plugin,
        "last_event": last_event_snap,
        "display_text_on_screen": display_text,
        "recent_plugins_active": recent_list,
        "system_state": {
            "llm_host_online": bool(llm_online),
            "network_mode": network_mode,
        },
    }
    return copy.deepcopy(snapshot)


def format_state_before_for_prompt(state_before: dict[str, Any]) -> str:
    """Format a compact, high-signal summary of `state_before` for the LLM chat prompt."""
    ev = state_before.get("last_event") if isinstance(state_before.get("last_event"), dict) else {}
    sys_st = state_before.get("system_state") if isinstance(state_before.get("system_state"), dict) else {}
    compact = {
        "when": f"{state_before.get('day_of_week', '')} {state_before.get('time_of_day', '')} ({state_before.get('timestamp', '')})",
        "evolution_stage": state_before.get("evolution_stage", ""),
        "active_plugin": state_before.get("active_plugin", ""),
        "outfit_or_sprite": state_before.get("outfit_or_sprite", ""),
        "mood": state_before.get("mood", ""),
        "display_text_on_screen": state_before.get("display_text_on_screen", ""),
        "last_event": {
            "plugin": ev.get("plugin", ""),
            "header": ev.get("header", ""),
            "summary": ev.get("summary", ""),
        },
        "recent_plugins_active": state_before.get("recent_plugins_active", []),
        "system_state": sys_st,
    }
    return json.dumps(compact, ensure_ascii=True)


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


def infer_offline_chat_reply(
    message: str,
    *,
    eink_max_chars: int = 70,
    live_state: dict[str, Any] | None = None,
) -> tuple[str, str, str, str, str]:
    """Deterministic zero-LLM fallback reply + mood + feedback extraction when LLMs are unreachable."""
    clean_msg = sanitize_caption(message, max_length=240)
    low = clean_msg.lower()
    state = live_state or {}
    cur_plugin = str(state.get("plugin_id") or "core_hoodie")
    cur_emotion = str(state.get("emotion") or "idle")

    feedback_signal = ""
    memory_note = ""

    if any(k in low for k in ("love", "awesome", "great", "nice", "cool", "thank", "good job", "cute", "perfect")):
        mood = "grateful"
        reply = "Appreciate that, honestly made my afternoon on the desk a little brighter."
        eink = "Thanks! Always good to hear from you."
        feedback_signal = f"Positive user feedback during {cur_plugin}/{cur_emotion}: {clean_msg[:100]}"
        memory_note = f"Owner praised ByteSloth ({cur_plugin}/{cur_emotion}): {clean_msg[:90]}"
    elif any(k in low for k in ("stop", "less", "more", "change", "fix", "bug", "add ", "feature", "sprite", "outfit", "plugin", "too often", "boring")):
        mood = "thinking"
        reply = "Got it, I'll keep that in mind for how I behave around here."
        eink = "Got it! Keeping that in mind."
        feedback_signal = f"User behavior/plugin request: {clean_msg[:120]}"
        memory_note = f"Owner feedback for evolution: {clean_msg[:100]}"
    elif "?" in clean_msg or any(k in low for k in ("how ", "what ", "why ", "when ", "status", "vitals", "temp")):
        mood = "thinking"
        reply = "Half-asleep on standby right now, so my brain's offline — ask me again in a bit."
        eink = "Offline right now. Ask me again in a bit!"
    elif any(k in low for k in ("hi", "hello", "hey", "morning", "evening", "yo ", "sup")):
        mood = "chatting"
        reply = "Hey! Just hanging out on the desk, taking it slow as usual."
        eink = "Hey! Taking it slow on the desk."
    else:
        mood = "listening"
        reply = "Got your note — brain's on a quiet nap right now, but I heard you."
        eink = "Heard you! Brain is taking a quick nap."
        if len(clean_msg) >= 12:
            feedback_signal = f"User remark ({cur_plugin}/{cur_emotion}): {clean_msg[:110]}"

    return (
        sanitize_caption(reply, max_length=260),
        sanitize_caption(eink, max_length=max(20, min(70, int(eink_max_chars)))),
        mood,
        sanitize_caption(memory_note, max_length=140) if memory_note else "",
        sanitize_caption(feedback_signal, max_length=160) if feedback_signal else "",
    )


class DirectChatStore:
    """Rotating JSONL conversation log + active e-ink reply overlay persistence."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.history_path = self.data_dir / "direct_chat_history.jsonl"
        self.overlay_path = self.data_dir / "direct_chat_state.json"

    def list_turns(self, limit: int = 20) -> list[ChatTurnRecord]:
        """Return most recent `limit` chat turns in newest-first order."""
        if not self.history_path.exists():
            return []
        records: list[ChatTurnRecord] = []
        try:
            for line in self.history_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(ChatTurnRecord.model_validate_json(line))
                except Exception:
                    continue
        except Exception as exc:
            logger.warning("Failed reading %s: %s", self.history_path, exc)
            return []
        records.reverse()
        return records[: max(1, int(limit))]

    def append_turn(self, turn: ChatTurnRecord, *, max_stored_messages: int = 500) -> ChatTurnRecord:
        cap = max(20, int(max_stored_messages))
        append_jsonl_line(self.history_path, turn.model_dump_json())
        # Compact/rotate JSONL when line count grows past cap
        try:
            lines = [ln for ln in self.history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if len(lines) > cap:
                trimmed = lines[-cap:]
                atomic_write_text(self.history_path, "\n".join(trimmed) + "\n")
        except Exception as exc:
            logger.warning("Failed rotating %s: %s", self.history_path, exc)
        return turn

    def save_active_overlay(self, overlay: dict[str, Any]) -> None:
        atomic_write_json(self.overlay_path, overlay)

    def clear_active_overlay(self) -> None:
        atomic_write_json(self.overlay_path, {"active": False, "expires_at": None})

    def load_active_overlay(self, now_utc: datetime | None = None) -> dict[str, Any] | None:
        if not self.overlay_path.exists():
            return None
        try:
            raw = json.loads(self.overlay_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, dict) or not raw.get("active"):
            return None
        exp = _parse_iso(raw.get("expires_at"))
        ref = now_utc or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        if exp is None or ref >= exp:
            return None
        return raw

    def get_recent_evolution_signals(
        self,
        limit: int = 12,
        *,
        since: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract recent user dialogs & feedback signals with full state_before / state_after context."""
        since_dt: datetime | None = None
        if isinstance(since, datetime):
            since_dt = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        elif isinstance(since, str) and since.strip():
            since_dt = _parse_iso(since)

        turns = self.list_turns(limit=max(limit * 3, 50))
        signals: list[dict[str, Any]] = []
        for t in turns:
            if since_dt is not None:
                t_dt = _parse_iso(t.timestamp)
                if t_dt is None or t_dt < since_dt:
                    continue
            state_before_copy = copy.deepcopy(t.state_before) if t.state_before else {}
            state_after_copy = copy.deepcopy(t.state_after) if t.state_after else {}
            entry: dict[str, Any] = {
                "id": t.id,
                "timestamp": t.timestamp,
                "source": t.source,
                "user_message": t.user_message[:160],
                "mood": t.mood,
                "context": f"{t.context_plugin}/{t.context_emotion}".strip("/"),
                "state_snapshot": copy.deepcopy(state_before_copy),
                "state_before": state_before_copy,
                "state_after": state_after_copy,
            }
            if t.feedback_signal:
                entry["feedback_signal"] = t.feedback_signal
            if t.offline_queued:
                entry["offline_queued"] = True
            signals.append(entry)
            if len(signals) >= limit:
                break
        return signals


class DirectChatService:
    """Channel-agnostic Direct Chat brain handling Web Admin, Telegram, or future adapters."""

    def __init__(self, data_dir: Path) -> None:
        self.store = DirectChatStore(data_dir)

    async def handle_message(
        self,
        incoming: IncomingMessage,
        settings: dict[str, Any],
        *,
        model_router: Any = None,
        soul: Any = None,
        live_state: dict[str, Any] | None = None,
        active_plugins: list[str] | None = None,
        sprite_registry: Any = None,
        state_before: dict[str, Any] | None = None,
        recent_plugins_active: list[str] | None = None,
        last_event: dict[str, Any] | None = None,
        applied_proposals: int = 0,
        now_utc: datetime | None = None,
        now_local: datetime | None = None,
    ) -> OutgoingReply:
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        # Capture immutable state_before snapshot BEFORE invoking any LLM
        captured_before = (
            copy.deepcopy(state_before)
            if state_before is not None
            else capture_state_snapshot(
                live_state=live_state,
                soul=soul,
                model_router=model_router,
                recent_plugins_active=recent_plugins_active,
                last_event=last_event,
                applied_proposals=applied_proposals,
                now_local=now_local or now,
            )
        )

        max_hist = max(1, min(20, int(settings.get("max_history_context", 6))))
        max_stored = max(20, int(settings.get("max_stored_messages", 500)))
        display_min = max(1, min(180, int(settings.get("eink_display_duration_min", 15))))
        eink_max = max(20, min(70, int(settings.get("eink_max_chars", 70))))
        use_llm = bool(settings.get("use_llm", True))

        recent_turns = list(reversed(self.store.list_turns(limit=max_hist)))
        history_ctx = [
            {
                "time": t.timestamp,
                "source": t.source,
                "user": t.user_message,
                "sloth": t.reply,
                "mood": t.mood,
            }
            for t in recent_turns
        ]
        state_obj = live_state or {
            "plugin_id": captured_before.get("active_plugin", "core_hoodie"),
            "emotion": captured_before.get("mood", "idle"),
            "caption": captured_before.get("display_text_on_screen", ""),
        }

        used_llm = False
        offline_queued = False
        provider_name = "On-Device Autonomous Soul"
        model_name = "autonomous-soul"
        reply_text = ""
        eink_reply = ""
        mood = "chatting"
        chosen_sprite = ""
        memory_note = ""
        feedback_signal = ""

        if use_llm and model_router is not None and model_router.has_enabled_providers():
            if soul is not None:
                try:
                    soul_ctx = soul.format_soul_context_for_prompt(
                        memory_limit=6,
                        plugin_id="direct_chat",
                        hour=(now_local or now).hour,
                        query_text=incoming.message,
                        timeline_detail="compact",
                    )
                except TypeError:
                    soul_ctx = soul.format_soul_context_for_prompt(memory_limit=6)
            else:
                soul_ctx = {}
            state_before_summary = format_state_before_for_prompt(captured_before)
            recent_chat_text = " ".join(t.user_message for t in recent_turns[-2:])
            pool_query = f"{incoming.message} {recent_chat_text}"
            rot_seed = int(getattr(getattr(soul, "identity", None), "total_thoughts", 0) or 0) + len(recent_turns)
            shared_pool_block = _format_shared_sprites_for_chat(
                sprite_registry, query_text=pool_query, limit=24, rotation_seed=rot_seed
            )
            prompt = (
                "Background context for your awareness only — NEVER echo raw JSON keys, "
                "snake_case IDs, or percentages into `reply` unless the user asks:\n"
                f"State Right Before User Message (what user sees on e-ink right now):\n{state_before_summary}\n"
                f"Enabled Plugins: {json.dumps((active_plugins or [])[:16], ensure_ascii=True)}\n"
                f"Living Soul Snapshot:\n{json.dumps(soul_ctx, ensure_ascii=True)}\n"
                f"Recent Direct Chat History (oldest to newest):\n{json.dumps(history_ctx, ensure_ascii=False)}\n"
                f"{shared_pool_block}\n"
                f"New Incoming Message (via {incoming.source}):\n{incoming.message}\n\n"
                f"Respond with JSON matching ChatReplyOutput (`reply`, `eink_reply` <= {eink_max} ASCII chars, "
                f"`mood`, `sprite`, `memory_note`, `feedback_signal`)."
            )
            try:
                res = await model_router.generate_structured(
                    ChatReplyOutput,
                    system_instruction=DIRECT_CHAT_SYSTEM_PROMPT,
                    user_prompt=prompt,
                    temperature=0.8,
                    max_output_tokens=420,
                    timeout_override=CHAT_LLM_TIMEOUT_SEC,
                    pool="smart",
                )
            except Exception as exc:
                logger.warning("DirectChatService LLM call failed: %s", exc)
                res = None

            if res is not None and res.parsed is not None:
                parsed: ChatReplyOutput = res.parsed
                used_llm = True
                provider_name = res.provider_name
                model_name = res.model
                reply_text = _sanitize_chat_text(parsed.reply, max_length=360)
                eink_reply = sanitize_caption(parsed.eink_reply or parsed.reply, max_length=eink_max)
                mood = parsed.mood if parsed.mood in VALID_CHAT_MOODS else "chatting"
                raw_spr = str(parsed.sprite or "").strip()
                if raw_spr in VALID_CHAT_MOODS:
                    chosen_sprite = raw_spr
                elif raw_spr and sprite_registry is not None:
                    matched = sprite_registry.get_qualified(raw_spr)
                    if matched is not None:
                        chosen_sprite = (
                            matched.sprite_id
                            if matched.namespace == "direct_chat"
                            else matched.qualified_id
                        )
                if not chosen_sprite:
                    chosen_sprite = mood
                memory_note = sanitize_caption(parsed.memory_note, max_length=140) if parsed.memory_note.strip() else ""
                feedback_signal = (
                    sanitize_caption(parsed.feedback_signal, max_length=160)
                    if parsed.feedback_signal.strip()
                    else ""
                )

        if not used_llm:
            offline_queued = True
            reply_text, eink_reply, mood, memory_note, feedback_signal = infer_offline_chat_reply(
                incoming.message,
                eink_max_chars=eink_max,
                live_state=state_obj,
            )
            chosen_sprite = match_shared_sprite_from_message(incoming.message, sprite_registry) or mood

        turn_id = f"chat_{uuid.uuid4().hex[:10]}"
        ts_iso = now.isoformat(timespec="seconds")

        outfit_after = (
            chosen_sprite.replace(":", "/")
            if ":" in chosen_sprite
            else f"direct_chat/{chosen_sprite}"
        )
        state_after = {
            "mood": mood,
            "sprite": chosen_sprite,
            "eink_reply": eink_reply,
            "outfit_or_sprite": outfit_after,
            "active_plugin": "direct_chat",
            "display_text_on_screen": eink_reply,
            "timestamp": ts_iso,
        }

        turn = ChatTurnRecord(
            id=turn_id,
            timestamp=ts_iso,
            source=incoming.source,
            sender_id=incoming.sender_id,
            user_message=_sanitize_chat_text(incoming.message, max_length=600),
            reply=reply_text,
            eink_reply=eink_reply,
            mood=mood,
            sprite=chosen_sprite,
            memory_note=memory_note,
            feedback_signal=feedback_signal,
            offline_queued=offline_queued,
            used_llm=used_llm,
            provider_name=provider_name,
            model=model_name,
            context_plugin=str(captured_before.get("active_plugin") or ""),
            context_emotion=str(captured_before.get("mood") or ""),
            state_before=copy.deepcopy(captured_before),
            state_after=copy.deepcopy(state_after),
        )
        self.store.append_turn(turn, max_stored_messages=max_stored)

        # Save active e-ink overlay state so `direct_chat` holds the reply cleanly for `display_min` minutes
        expires_at = (now + timedelta(minutes=display_min)).isoformat(timespec="seconds")
        badge = "TG CHAT" if incoming.source == "telegram" else "CHAT"
        info_line = _format_eink_info_line(incoming.source, incoming.message, max_length=22)
        self.store.save_active_overlay(
            {
                "active": True,
                "turn_id": turn_id,
                "source": incoming.source,
                "badge": badge,
                "mood": mood,
                "sprite": chosen_sprite,
                "eink_reply": eink_reply,
                "reply": reply_text,
                "info_line": info_line,
                "created_at": ts_iso,
                "expires_at": expires_at,
                "event_signature": f"direct_chat:{turn_id}",
            }
        )

        # Feed distilled memory & positive social morale directly into ByteSloth's Living Soul
        if soul is not None:
            if memory_note:
                try:
                    soul.add_memory(
                        memory_note,
                        category="user_chat",
                        source="user",
                        provider_imprint=f"{provider_name} [{model_name}]" if used_llm else "Direct Chat",
                    )
                except Exception as exc:
                    logger.debug("DirectChat soul memory save skipped: %s", exc)
            try:
                soul.identity.morale = min(100, int(soul.identity.morale) + (4 if mood == "grateful" else 2))
                soul.identity.curiosity = min(100, int(soul.identity.curiosity) + 1)
                soul._save_identity()
            except Exception:
                pass

        return OutgoingReply(
            id=turn_id,
            reply=reply_text,
            eink_reply=eink_reply,
            mood=mood,
            sprite=chosen_sprite,
            memory_note=memory_note,
            feedback_signal=feedback_signal,
            offline_queued=offline_queued,
            used_llm=used_llm,
            provider_name=provider_name,
            model=model_name,
            source=incoming.source,
            timestamp=ts_iso,
            state_before=copy.deepcopy(captured_before),
            state_after=copy.deepcopy(state_after),
        )
