"""Channel-agnostic transport adapters for ByteSloth Direct Chat.

Supports:
- `WebAdminChannel` (enabled by default): request/response bridge for FastAPI `/api/chat` and Admin UI.
- `TelegramChannel` (disabled by default): lightweight outbound HTTPS long-polling (`getUpdates` +
  `sendMessage`) via `httpx.AsyncClient` with strict integer `allowed_chat_ids` allowlisting and zero
  inbound ports (`ufw` stays completely closed).
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import os
import re
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MessageHandler = Callable[["IncomingMessage"], Awaitable["OutgoingReply"]]
SpriteResolver = Callable[[str], tuple[str, tuple[Path, ...]] | None]


def build_sprite_gif_bytes(
    frame_paths: tuple[Path, ...] | list[Path],
    *,
    scale: int = 2,
    pad: int = 8,
    duration_ms: int = 330,
) -> bytes:
    """Render 1-bit sprite frames into a crisp upscaled looping GIF for Telegram."""
    pil_frames: list[Image.Image] = []
    for raw_path in frame_paths:
        path = Path(raw_path)
        if not path.is_file():
            continue
        with Image.open(path) as im:
            gray = im.convert("L")
            w, h = gray.size
            canvas = Image.new("L", (w + 2 * pad, h + 2 * pad), color=255)
            canvas.paste(gray, (pad, pad))
            if scale > 1:
                canvas = canvas.resize(
                    (canvas.width * scale, canvas.height * scale),
                    Image.Resampling.NEAREST,
                )
            bw = canvas.point(lambda p: 0 if p < 128 else 255, mode="1").convert("P")
            pil_frames.append(bw)

    if not pil_frames:
        raise ValueError("No readable sprite frames found for GIF animation.")
    if len(pil_frames) == 1:
        pil_frames.append(pil_frames[0].copy())

    buf = io.BytesIO()
    pil_frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=pil_frames[1:],
        duration=max(80, int(duration_ms)),
        loop=0,
        optimize=True,
    )
    return buf.getvalue()


def build_sprite_sticker_webp_bytes(
    frame_path: Path,
    *,
    max_side: int = 512,
    outline_px: int = 2,
) -> bytes:
    """Convert a 1-bit sprite frame into a 512px transparent WebP sticker with crisp white halo."""
    path = Path(frame_path)
    if not path.is_file():
        raise ValueError(f"Sprite frame not found for sticker: {path}")

    pad = max(2, int(outline_px) + 2)
    with Image.open(path) as im:
        gray = im.convert("L")
        orig_w, orig_h = gray.size
        padded = Image.new("L", (orig_w + 2 * pad, orig_h + 2 * pad), color=255)
        padded.paste(gray, (pad, pad))

    w, h = padded.size
    src = padded.tobytes()
    total = w * h
    is_white = [px >= 128 for px in src]
    is_bg = [False] * total
    queue: deque[int] = deque()

    for x in range(w):
        for idx in (x, (h - 1) * w + x):
            if is_white[idx] and not is_bg[idx]:
                is_bg[idx] = True
                queue.append(idx)
    for y in range(1, h - 1):
        for idx in (y * w, y * w + (w - 1)):
            if is_white[idx] and not is_bg[idx]:
                is_bg[idx] = True
                queue.append(idx)

    while queue:
        cur = queue.popleft()
        cx = cur % w
        cy = cur // w
        if cx > 0 and is_white[cur - 1] and not is_bg[cur - 1]:
            is_bg[cur - 1] = True
            queue.append(cur - 1)
        if cx + 1 < w and is_white[cur + 1] and not is_bg[cur + 1]:
            is_bg[cur + 1] = True
            queue.append(cur + 1)
        if cy > 0 and is_white[cur - w] and not is_bg[cur - w]:
            is_bg[cur - w] = True
            queue.append(cur - w)
        if cy + 1 < h and is_white[cur + w] and not is_bg[cur + w]:
            is_bg[cur + w] = True
            queue.append(cur + w)

    has_outline = [False] * total
    if outline_px > 0:
        for idx in range(total):
            if not is_bg[idx]:
                continue
            cx = idx % w
            cy = idx // w
            x0, x1 = max(0, cx - outline_px), min(w - 1, cx + outline_px)
            y0, y1 = max(0, cy - outline_px), min(h - 1, cy + outline_px)
            found = False
            for ny in range(y0, y1 + 1):
                row_off = ny * w
                for nx in range(x0, x1 + 1):
                    if not is_bg[row_off + nx]:
                        found = True
                        break
                if found:
                    break
            has_outline[idx] = found

    rgba = bytearray(total * 4)
    for idx in range(total):
        off = idx * 4
        if not is_bg[idx]:
            if is_white[idx]:
                rgba[off : off + 4] = b"\xff\xff\xff\xff"
            else:
                rgba[off : off + 4] = b"\x00\x00\x00\xff"
        elif has_outline[idx]:
            rgba[off : off + 4] = b"\xff\xff\xff\xff"

    sticker_im = Image.frombytes("RGBA", (w, h), bytes(rgba))
    if w >= h:
        new_w = max_side
        new_h = max(1, round(h * max_side / w))
    else:
        new_h = max_side
        new_w = max(1, round(w * max_side / h))
    sticker_im = sticker_im.resize((new_w, new_h), Image.Resampling.NEAREST)

    out = io.BytesIO()
    sticker_im.save(out, format="WEBP", lossless=True)
    return out.getvalue()


def format_telegram_html_reply(reply: OutgoingReply) -> str:
    """Format ByteSloth's Telegram reply cleanly with HTML tags and escaped values."""
    sprite_raw = (reply.sprite or reply.mood or "chatting").strip().replace(":", " / ")
    esc_sprite = html.escape(sprite_raw, quote=False)
    esc_reply = html.escape((reply.reply or "").strip(), quote=False)
    esc_eink = html.escape((reply.eink_reply or "").strip(), quote=False)
    esc_mood = html.escape((reply.mood or "chatting").strip(), quote=False)
    source_model = (reply.model or reply.provider_name or "autonomous-soul").strip()
    esc_model = html.escape(source_model, quote=False)

    parts = [
        f"<b>🦥 ByteSloth</b> · <code>{esc_sprite}</code>",
        "",
        esc_reply,
    ]
    if esc_eink and (reply.eink_reply or "").strip() != (reply.reply or "").strip():
        parts.extend(["", f"<blockquote><code>E-INK</code> {esc_eink}</blockquote>"])
    parts.extend(["", f"<i>{esc_model} · mood: {esc_mood}</i>"])
    return "\n".join(parts)


class IncomingMessage(BaseModel):
    """Normalized inbound user message from any chat transport channel."""

    message: str = Field(min_length=1, max_length=1200)
    source: str = "web_admin"
    sender_id: str = "admin"
    chat_id: int | None = None
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


class OutgoingReply(BaseModel):
    """Normalized ByteSloth response returned to the originating channel & rendered on e-ink."""

    id: str = ""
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
    source: str = "web_admin"
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    state_before: dict[str, Any] = Field(default_factory=dict)
    state_after: dict[str, Any] = Field(default_factory=dict)


def resolve_channel_config(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Support both nested `channels: {web_admin, telegram}` and flat plugin.yaml keys."""
    nested = settings.get("channels") if isinstance(settings.get("channels"), dict) else {}
    web_cfg = nested.get("web_admin") if isinstance(nested.get("web_admin"), dict) else {}
    tg_cfg = nested.get("telegram") if isinstance(nested.get("telegram"), dict) else {}

    raw_ids = tg_cfg.get("allowed_chat_ids")
    if raw_ids is None:
        raw_ids = settings.get("telegram_allowed_chat_ids", [])

    allowed_ids: list[int] = []
    if isinstance(raw_ids, str):
        raw_tokens = [tok.strip() for tok in raw_ids.replace("\n", ",").split(",") if tok.strip()]
    elif isinstance(raw_ids, list):
        raw_tokens = [str(tok).strip() for tok in raw_ids if str(tok).strip()]
    else:
        raw_tokens = []
    for tok in raw_tokens:
        try:
            allowed_ids.append(int(tok))
        except ValueError:
            continue

    raw_mode = str(
        tg_cfg.get("reply_mode") or settings.get("telegram_reply_mode") or ""
    ).strip().lower()
    if raw_mode in {"sticker", "animation", "text"}:
        reply_mode = raw_mode
    elif "send_sprite_animation" in tg_cfg or "telegram_send_sprite_animation" in settings:
        anim_flag = bool(
            tg_cfg.get("send_sprite_animation")
            if "send_sprite_animation" in tg_cfg
            else settings.get("telegram_send_sprite_animation")
        )
        reply_mode = "animation" if anim_flag else "text"
    else:
        reply_mode = "sticker"

    return {
        "web_admin": {
            "enabled": bool(
                web_cfg.get("enabled")
                if "enabled" in web_cfg
                else settings.get("web_admin_enabled", True)
            ),
        },
        "telegram": {
            "enabled": bool(
                tg_cfg.get("enabled")
                if "enabled" in tg_cfg
                else settings.get("telegram_enabled", False)
            ),
            "bot_token_env": str(
                tg_cfg.get("bot_token_env")
                or settings.get("telegram_bot_token_env")
                or "BYTESLOTH_TG_TOKEN"
            ).strip(),
            "allowed_chat_ids": sorted(set(allowed_ids)),
            "poll_timeout_sec": max(
                5,
                min(
                    50,
                    int(
                        tg_cfg.get("poll_timeout_sec")
                        or settings.get("telegram_poll_timeout_sec")
                        or 25
                    ),
                ),
            ),
            "reply_mode": reply_mode,
            "send_sprite_animation": reply_mode == "animation",
        },
    }


class BaseChatChannel(ABC):
    """Abstract base transport adapter for ByteSloth Direct Chat."""

    channel_id: str = "base"

    @abstractmethod
    def is_enabled(self, settings: dict[str, Any]) -> bool:
        """Return True if this channel is enabled in plugin settings."""

    @abstractmethod
    async def send_reply(self, incoming: IncomingMessage, reply: OutgoingReply) -> bool:
        """Deliver `reply` back over this transport channel."""

    async def start(self, handler: MessageHandler, settings: dict[str, Any]) -> None:
        """Optional background listener lifecycle hook."""
        return None

    async def stop(self) -> None:
        """Optional graceful shutdown hook."""
        return None


class WebAdminChannel(BaseChatChannel):
    """Synchronous request/response adapter for FastAPI `/api/chat` and the Admin Web UI."""

    channel_id = "web_admin"

    def is_enabled(self, settings: dict[str, Any]) -> bool:
        return bool(resolve_channel_config(settings)["web_admin"]["enabled"])

    async def send_reply(self, incoming: IncomingMessage, reply: OutgoingReply) -> bool:
        # WebAdminChannel delivers replies inline in the HTTP JSON response
        return True


def _extract_telegram_update(upd: dict[str, Any]) -> tuple[int | None, str, str]:
    """Normalize Telegram text, media captions, stickers, dice emojis, and reactions."""
    msg = upd.get("message")
    if isinstance(msg, dict):
        chat_obj = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        chat_id = chat_obj.get("id")
        if not isinstance(chat_id, int):
            return None, "", ""
        from_obj = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        sender = str(from_obj.get("username") or from_obj.get("id") or chat_id)

        text = str(msg.get("text") or "").strip()
        if not text:
            text = str(msg.get("caption") or "").strip()
        if not text and isinstance(msg.get("sticker"), dict):
            emoji = str(msg["sticker"].get("emoji") or "").strip()
            text = f"[Sticker {emoji}]" if emoji else "[Sticker]"
        if not text and isinstance(msg.get("dice"), dict):
            dice = msg["dice"]
            emoji = str(dice.get("emoji") or "").strip()
            val = dice.get("value")
            if emoji and val is not None:
                text = f"[Dice {emoji} rolled {val}]"
            elif emoji:
                text = f"[Dice {emoji}]"
            else:
                text = "[Dice]"
        if not text:
            if msg.get("photo"):
                text = "[Sent a photo]"
            elif msg.get("animation"):
                text = "[Sent a GIF]"
        return (chat_id, sender, text) if text else (None, "", "")

    rx = upd.get("message_reaction")
    if isinstance(rx, dict):
        chat_obj = rx.get("chat") if isinstance(rx.get("chat"), dict) else {}
        chat_id = chat_obj.get("id")
        if not isinstance(chat_id, int):
            return None, "", ""
        user_obj = rx.get("user") if isinstance(rx.get("user"), dict) else {}
        sender = str(user_obj.get("username") or user_obj.get("id") or chat_id)
        old_emojis = {
            str(r.get("emoji"))
            for r in (rx.get("old_reaction") or [])
            if isinstance(r, dict) and r.get("emoji")
        }
        added = [
            str(r.get("emoji"))
            for r in (rx.get("new_reaction") or [])
            if isinstance(r, dict) and r.get("emoji") and str(r.get("emoji")) not in old_emojis
        ]
        if added:
            return chat_id, sender, f"[Reacted with {' '.join(added)}]"

    return None, "", ""


class TelegramChannel(BaseChatChannel):
    """Outbound HTTPS long-polling Telegram Bot adapter (fail-closed `allowed_chat_ids`)."""

    channel_id = "telegram"
    API_BASE = "https://api.telegram.org"

    def __init__(
        self,
        http_transport: httpx.AsyncBaseTransport | None = None,
        sprite_resolver: SpriteResolver | None = None,
    ) -> None:
        self._transport = http_transport
        self._sprite_resolver: SpriteResolver | None = sprite_resolver
        self._animation_file_ids: dict[str, str] = {}
        self._sticker_file_ids: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._offset: int = 0
        self._active_token_env: str = "BYTESLOTH_TG_TOKEN"

    def set_sprite_resolver(self, resolver: SpriteResolver | None) -> None:
        self._sprite_resolver = resolver

    def is_enabled(self, settings: dict[str, Any]) -> bool:
        cfg = resolve_channel_config(settings)["telegram"]
        return bool(cfg["enabled"])

    def resolve_bot_token(self, settings: dict[str, Any]) -> str:
        cfg = resolve_channel_config(settings)["telegram"]
        env_name = cfg["bot_token_env"] or "BYTESLOTH_TG_TOKEN"
        return os.environ.get(env_name, "").strip()

    @staticmethod
    def is_chat_allowed(chat_id: int | None, allowed_chat_ids: list[int]) -> bool:
        """Strict fail-closed allowlist check: empty list drops everything."""
        if chat_id is None or not allowed_chat_ids:
            return False
        return int(chat_id) in allowed_chat_ids

    def _client(self, timeout_sec: float) -> httpx.AsyncClient:
        if self._transport is not None:
            return httpx.AsyncClient(timeout=timeout_sec, transport=self._transport)
        return httpx.AsyncClient(timeout=timeout_sec)

    async def _send_html_text_reply(
        self,
        *,
        token: str,
        chat_id: int,
        reply: OutgoingReply,
    ) -> bool:
        url = f"{self.API_BASE}/bot{token}/sendMessage"
        html_text = format_telegram_html_reply(reply)
        try:
            async with self._client(timeout_sec=10.0) as client:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": int(chat_id),
                        "text": html_text,
                        "parse_mode": "HTML",
                    },
                )
                if resp.status_code == 400:
                    resp = await client.post(
                        url,
                        json={"chat_id": int(chat_id), "text": reply.reply},
                    )
                resp.raise_for_status()
                return True
        except Exception as exc:
            logger.warning("TelegramChannel sendMessage failed: %s", exc)
            return False

    async def _send_static_sticker(
        self,
        *,
        token: str,
        chat_id: int,
        sprite_ref: str,
        cache_key: str,
        frame_path: Path,
    ) -> None:
        sticker_url = f"{self.API_BASE}/bot{token}/sendSticker"
        cached_id = self._sticker_file_ids.get(cache_key)
        if cached_id:
            try:
                async with self._client(timeout_sec=10.0) as client:
                    resp = await client.post(
                        sticker_url,
                        json={
                            "chat_id": int(chat_id),
                            "sticker": cached_id,
                            "disable_notification": True,
                        },
                    )
                    resp.raise_for_status()
                    return
            except Exception as exc:
                logger.debug("Telegram cached sticker failed (%s): %s", cache_key, exc)
                self._sticker_file_ids.pop(cache_key, None)

        try:
            webp_bytes = await asyncio.to_thread(build_sprite_sticker_webp_bytes, frame_path)
            safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", sprite_ref).strip("_") or "sloth"
            async with self._client(timeout_sec=15.0) as client:
                resp = await client.post(
                    sticker_url,
                    data={"chat_id": str(int(chat_id)), "disable_notification": "true"},
                    files={"sticker": (f"{safe_name}.webp", webp_bytes, "image/webp")},
                )
                resp.raise_for_status()
                body = resp.json()
            res_obj = body.get("result") if isinstance(body, dict) else {}
            stk_obj = res_obj.get("sticker") if isinstance(res_obj, dict) else {}
            new_file_id = stk_obj.get("file_id") if isinstance(stk_obj, dict) else None
            if isinstance(new_file_id, str) and new_file_id:
                if len(self._sticker_file_ids) >= 64:
                    oldest_key = next(iter(self._sticker_file_ids))
                    self._sticker_file_ids.pop(oldest_key, None)
                self._sticker_file_ids[cache_key] = new_file_id
        except Exception as exc:
            logger.warning(
                "TelegramChannel sendSticker failed for '%s', continuing with text: %s",
                sprite_ref,
                exc,
            )

    async def send_reply(
        self,
        incoming: IncomingMessage,
        reply: OutgoingReply,
        *,
        bot_token: str | None = None,
        send_animation: bool | None = None,
        reply_mode: str | None = None,
    ) -> bool:
        if incoming.chat_id is None:
            return False
        token = (bot_token or os.environ.get(self._active_token_env, "")).strip()
        if not token:
            return False

        if reply_mode in {"sticker", "animation", "text"}:
            mode = reply_mode
        elif send_animation is True:
            mode = "animation"
        elif send_animation is False:
            mode = "text"
        else:
            mode = "sticker"

        if mode in {"sticker", "animation"} and self._sprite_resolver is not None:
            sprite_ref = (reply.sprite or reply.mood or "chatting").strip()
            resolved = self._sprite_resolver(sprite_ref)
            if resolved is not None:
                cache_key, frame_paths = resolved
                if frame_paths:
                    if mode == "sticker":
                        await self._send_static_sticker(
                            token=token,
                            chat_id=int(incoming.chat_id),
                            sprite_ref=sprite_ref,
                            cache_key=cache_key,
                            frame_path=frame_paths[0],
                        )
                        return await self._send_html_text_reply(
                            token=token, chat_id=int(incoming.chat_id), reply=reply
                        )

                    caption = format_telegram_html_reply(reply)[:1024]
                    anim_url = f"{self.API_BASE}/bot{token}/sendAnimation"
                    cached_id = self._animation_file_ids.get(cache_key)
                    if cached_id:
                        try:
                            async with self._client(timeout_sec=10.0) as client:
                                resp = await client.post(
                                    anim_url,
                                    json={
                                        "chat_id": int(incoming.chat_id),
                                        "animation": cached_id,
                                        "caption": caption,
                                        "parse_mode": "HTML",
                                    },
                                )
                                resp.raise_for_status()
                                return True
                        except Exception as exc:
                            logger.debug("Telegram cached animation failed (%s): %s", cache_key, exc)
                            self._animation_file_ids.pop(cache_key, None)

                    try:
                        gif_bytes = await asyncio.to_thread(build_sprite_gif_bytes, frame_paths)
                        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", sprite_ref).strip("_") or "sloth"
                        async with self._client(timeout_sec=15.0) as client:
                            resp = await client.post(
                                anim_url,
                                data={
                                    "chat_id": str(int(incoming.chat_id)),
                                    "caption": caption,
                                    "parse_mode": "HTML",
                                },
                                files={"animation": (f"{safe_name}.gif", gif_bytes, "image/gif")},
                            )
                            resp.raise_for_status()
                            body = resp.json()
                        res_obj = body.get("result") if isinstance(body, dict) else {}
                        anim_obj = (
                            res_obj.get("animation") or res_obj.get("document") or {}
                            if isinstance(res_obj, dict)
                            else {}
                        )
                        new_file_id = anim_obj.get("file_id") if isinstance(anim_obj, dict) else None
                        if isinstance(new_file_id, str) and new_file_id:
                            if len(self._animation_file_ids) >= 64:
                                oldest_key = next(iter(self._animation_file_ids))
                                self._animation_file_ids.pop(oldest_key, None)
                            self._animation_file_ids[cache_key] = new_file_id
                        return True
                    except Exception as exc:
                        logger.warning(
                            "TelegramChannel sendAnimation failed for '%s', falling back to text: %s",
                            sprite_ref,
                            exc,
                        )

        return await self._send_html_text_reply(
            token=token, chat_id=int(incoming.chat_id), reply=reply
        )

    async def poll_once(
        self,
        handler: MessageHandler,
        settings: dict[str, Any],
    ) -> int:
        """Execute a single outbound long-poll `getUpdates` call and process allowlisted messages."""
        cfg = resolve_channel_config(settings)["telegram"]
        if not cfg["enabled"]:
            return 0
        token = self.resolve_bot_token(settings)
        if not token:
            logger.debug("TelegramChannel enabled but env %s is empty", cfg["bot_token_env"])
            return 0

        self._active_token_env = cfg["bot_token_env"]
        allowed_ids: list[int] = list(cfg["allowed_chat_ids"])
        poll_timeout = int(cfg["poll_timeout_sec"])
        url = f"{self.API_BASE}/bot{token}/getUpdates"

        processed = 0
        try:
            async with self._client(timeout_sec=float(poll_timeout) + 8.0) as client:
                resp = await client.get(
                    url,
                    params={
                        "offset": self._offset,
                        "timeout": poll_timeout,
                        "allowed_updates": '["message","message_reaction"]',
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.debug("TelegramChannel getUpdates error: %s", exc)
            return 0

        for upd in data.get("result") or []:
            if not isinstance(upd, dict):
                continue
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int) and upd_id >= self._offset:
                self._offset = upd_id + 1

            chat_id, sender, text = _extract_telegram_update(upd)
            if not text or chat_id is None:
                continue

            # Strict fail-closed allowlist: silently drop unauthorized chat IDs
            if not self.is_chat_allowed(chat_id, allowed_ids):
                logger.debug("TelegramChannel silently dropped unauthorized chat_id=%s", chat_id)
                continue

            incoming = IncomingMessage(
                message=text[:1200],
                source="telegram",
                sender_id=sender,
                chat_id=chat_id,
            )
            try:
                reply = await handler(incoming)
                await self.send_reply(
                    incoming,
                    reply,
                    bot_token=token,
                    reply_mode=str(cfg.get("reply_mode") or "sticker"),
                )
                processed += 1
            except Exception as exc:
                logger.warning("TelegramChannel failed handling message from %s: %s", chat_id, exc)
        return processed

    async def start(self, handler: MessageHandler, settings: dict[str, Any]) -> None:
        if not self.is_enabled(settings):
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()

        async def _loop() -> None:
            logger.info("DirectChat TelegramChannel outbound long-poller started.")
            while not self._stop_event.is_set():
                try:
                    await self.poll_once(handler, settings)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("TelegramChannel poll iteration error: %s", exc)
                    await asyncio.sleep(5.0)
                await asyncio.sleep(1.0)

        self._task = asyncio.create_task(_loop(), name="bytesloth-direct-chat-telegram")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
