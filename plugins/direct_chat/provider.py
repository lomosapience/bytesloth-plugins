"""Direct Chat registry plugin (`direct_chat`) — self-contained two-way e-ink interaction & feedback channel.

Uses ByteSloth core's generic `PluginRuntime` hooks (`attach_runtime`, `on_start`, `on_stop`,
`on_settings_updated`, `handle_async_action`, `get_evolution_signals`) so zero plugin-specific
logic is needed in core.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.plugin_base import BasePlugin, PluginContext, PluginRuntime, Scenario
from app.models import sanitize_caption


def _load_sibling(module_key: str, filename: str):
    mod_name = f"bytesloth_plugin_direct_chat_{module_key}"
    # Reload cleanly when provider.py is hot-reloaded from a new zip install
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(
        mod_name, Path(__file__).resolve().parent / filename
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load sibling module {filename}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_channels_mod = _load_sibling("channels", "channels.py")
_service_mod = _load_sibling("chat_service", "chat_service.py")

IncomingMessage = _channels_mod.IncomingMessage
OutgoingReply = _channels_mod.OutgoingReply
TelegramChannel = _channels_mod.TelegramChannel
WebAdminChannel = _channels_mod.WebAdminChannel
resolve_channel_config = _channels_mod.resolve_channel_config

DirectChatService = _service_mod.DirectChatService
DirectChatStore = _service_mod.DirectChatStore
capture_state_snapshot = _service_mod.capture_state_snapshot
_format_eink_info_line = _service_mod._format_eink_info_line


class Plugin(BasePlugin):
    """Self-contained Direct Chat plugin backed by `PluginRuntime`, WebAdminChannel, and TelegramChannel."""

    def __init__(self, manifest, plugin_dir: Path) -> None:
        super().__init__(manifest, plugin_dir)
        self._data_dir_override: Path | None = None
        self.web_channel = WebAdminChannel()
        self.telegram_channel = TelegramChannel(sprite_resolver=self._resolve_telegram_sprite)
        self._active_settings: dict[str, Any] = {}

    def _resolve_telegram_sprite(self, sprite_ref: str) -> tuple[str, tuple[Path, ...]] | None:
        """Resolve a sprite reference or emotion into `(cache_key, frame_paths)` for Telegram GIFs."""
        ref = (sprite_ref or "chatting").strip()
        rt = self.runtime
        reg = getattr(rt, "sprite_registry", None) if rt is not None else None
        if reg is not None:
            entry = reg.resolve(self.manifest.id, ref, allow_cross_plugin=True)
            if entry is not None and entry.frames:
                try:
                    mtime = int(entry.frames[0].stat().st_mtime)
                except OSError:
                    mtime = 0
                return f"{entry.qualified_id}:{mtime}", entry.frames

        local_dir = self.plugin_dir / "sprites" / ref
        if not local_dir.is_dir():
            local_dir = self.plugin_dir / "sprites" / "chatting"
        if local_dir.is_dir():
            frames = tuple(sorted(local_dir.glob("frame_*.png")))
            if frames:
                try:
                    mtime = int(frames[0].stat().st_mtime)
                except OSError:
                    mtime = 0
                return f"direct_chat:{local_dir.name}:{mtime}", frames
        return None

    def attach_runtime(self, runtime: PluginRuntime) -> None:
        super().attach_runtime(runtime)
        self._data_dir_override = Path(runtime.data_dir)

    def _data_dir(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("data_dir"):
            return Path(str(settings["data_dir"]))
        if self.runtime is not None:
            return Path(self.runtime.data_dir)
        if self._data_dir_override is not None:
            return self._data_dir_override
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data
        return self.plugin_dir.parent.parent / "data"

    def _service(self, settings: dict[str, Any] | None = None) -> DirectChatService:
        return DirectChatService(self._data_dir(settings))

    def _store(self, settings: dict[str, Any] | None = None) -> DirectChatStore:
        return DirectChatStore(self._data_dir(settings))

    async def _sync_telegram(self, settings: dict[str, Any], enabled: bool) -> None:
        self._active_settings = dict(settings)
        if enabled and self.telegram_channel.is_enabled(settings):
            async def _on_tg_message(incoming: IncomingMessage) -> OutgoingReply:
                res = await self._process_message(incoming, dict(self._active_settings))
                return OutgoingReply.model_validate(res["chat"])

            await self.telegram_channel.start(_on_tg_message, settings)
        else:
            await self.telegram_channel.stop()

    async def on_start(self, settings: dict[str, Any]) -> None:
        await self._sync_telegram(settings, enabled=True)

    async def on_stop(self) -> None:
        await self.telegram_channel.stop()

    async def on_settings_updated(self, settings: dict[str, Any], enabled: bool) -> None:
        await self._sync_telegram(settings, enabled=enabled)

    async def _process_message(
        self,
        incoming: IncomingMessage,
        settings: dict[str, Any],
        now_local: datetime | None = None,
    ) -> dict[str, Any]:
        clean_msg = (incoming.message or "").strip()
        if not clean_msg:
            raise ValueError("Chat message cannot be empty.")

        ch_cfg = resolve_channel_config(settings)
        if incoming.source == "web_admin" and not ch_cfg["web_admin"]["enabled"]:
            raise ValueError("Web Admin chat channel is disabled in direct_chat settings.")

        rt = self.runtime
        state_before = rt.capture_state_snapshot() if rt is not None else None
        active_plugins = rt.get_enabled_plugin_ids() if rt is not None else []
        model_router = rt.model_router if rt is not None else None
        soul = rt.soul if rt is not None else None
        sprite_registry = getattr(rt, "sprite_registry", None) if rt is not None else None

        svc = self._service(settings)
        reply = await svc.handle_message(
            incoming,
            settings,
            model_router=model_router,
            soul=soul,
            active_plugins=active_plugins,
            sprite_registry=sprite_registry,
            state_before=state_before,
            now_local=now_local,
        )

        frame_dict = None
        if rt is not None:
            badge = "TG CHAT" if incoming.source == "telegram" else "CHAT"
            info_line = _format_eink_info_line(incoming.source, clean_msg, max_length=22)
            pushed = await rt.push_frame(
                plugin_id=self.manifest.id,
                emotion=reply.sprite or reply.mood,
                caption=reply.eink_reply,
                badge=badge,
                info_line=info_line,
                summary=f"Direct Chat ({incoming.source}): {clean_msg[:80]}",
                source=f"direct_chat:{incoming.source}",
                reason=f"Direct chat reply via {incoming.source} ({reply.provider_name}).",
                used_llm=reply.used_llm,
                model=reply.model,
                provider_name=reply.provider_name,
                memory_note=reply.memory_note,
                event_signature=f"direct_chat:{reply.id}",
                force_full=False,
            )
            frame_dict = pushed.get("frame") if isinstance(pushed, dict) else None
            apply_deltas_fn = getattr(rt, "apply_stat_deltas", None)
            if callable(apply_deltas_fn):
                chat_deltas: dict[str, int] = {"social": 8, "morale": 5, "stress": -4, "curiosity": 1}
                if reply.mood == "grateful":
                    chat_deltas["morale"] = 7
                elif reply.mood == "thinking":
                    chat_deltas["focus"] = 3
                try:
                    apply_deltas_fn(chat_deltas, source=f"direct_chat:{incoming.source}")
                except Exception as exc:
                    logger.debug("direct_chat stat delta update skipped: %s", exc)

        chat_out = reply.model_dump()
        chat_out["frame"] = frame_dict
        return {"ok": True, "chat": chat_out, "message": "Replied on e-ink!"}

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
        overlay = self._store(settings).load_active_overlay(now_utc=now_utc)
        if not overlay:
            return None

        chosen = str(overlay.get("sprite") or overlay.get("mood") or "chatting")
        sprite_reg = getattr(self.runtime, "sprite_registry", None) if self.runtime else None
        if chosen not in self.manifest.sprites:
            if not (sprite_reg is not None and sprite_reg.get_qualified(chosen) is not None):
                chosen = "chatting"
        eink_reply = str(overlay.get("eink_reply") or "Heard you!")
        badge = str(overlay.get("badge") or "CHAT")[:12]
        info_line = str(overlay.get("info_line") or "DIRECT CHAT")[:22]
        sig = str(overlay.get("event_signature") or f"direct_chat:{overlay.get('turn_id', 'active')}")

        return PluginContext(
            badge=badge,
            summary=f"Direct Chat active ({overlay.get('source', 'web_admin')}): {eink_reply}",
            details=(
                f"Direct Chat reply overlay is active. MUST choose emotion='{chosen}' "
                f"and keep caption crisp (<= 70 ASCII chars)."
            ),
            preferred_emotion=chosen,
            info_line=info_line,
            fallback_captions=[eink_reply],
            triggers_costume=True,
            event_signature=sig,
            live_poll_seconds=15,
            autonomous=True,
            stat_deltas={"social": 5, "morale": 3, "stress": -2},
        )

    def get_ui_state(self, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
        store = self._store(settings)
        now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
        overlay = store.load_active_overlay(now_utc=now_utc)
        turns = [t.model_dump() for t in store.list_turns(limit=30)]
        channels = resolve_channel_config(settings)
        return {
            "history": turns,
            "active_overlay": overlay,
            "channels": {
                "web_admin": channels["web_admin"],
                "telegram": {
                    "enabled": channels["telegram"]["enabled"],
                    "bot_token_env": channels["telegram"]["bot_token_env"],
                    "allowed_chat_count": len(channels["telegram"]["allowed_chat_ids"]),
                    "poll_timeout_sec": channels["telegram"]["poll_timeout_sec"],
                    "reply_mode": channels["telegram"]["reply_mode"],
                    "send_sprite_animation": channels["telegram"]["send_sprite_animation"],
                },
            },
            "settings": {
                "eink_display_duration_min": int(settings.get("eink_display_duration_min", 15)),
                "eink_max_chars": int(settings.get("eink_max_chars", 70)),
                "use_llm": bool(settings.get("use_llm", True)),
            },
        }

    async def handle_async_action(
        self,
        action: str,
        payload: dict[str, Any],
        now: datetime,
        settings: dict[str, Any],
    ) -> dict[str, Any] | None:
        if action == "send_message":
            incoming = IncomingMessage(
                message=str(payload.get("message") or ""),
                source=str(payload.get("source") or "web_admin"),
                sender_id=str(payload.get("sender_id") or "admin"),
                chat_id=payload.get("chat_id"),
            )
            return await self._process_message(incoming, settings, now_local=now)
        return None

    def handle_action(
        self, action: str, payload: dict[str, Any], now: datetime, settings: dict[str, Any]
    ) -> dict[str, Any]:
        if action == "clear_overlay":
            self._store(settings).clear_active_overlay()
            return {"ok": True, "cleared": True}
        raise ValueError(f"Unsupported direct_chat action: {action!r}")

    def get_evolution_signals(
        self,
        limit: int = 12,
        since: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        return self._store().get_recent_evolution_signals(limit=limit, since=since)

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="chat_chatting",
                label="Chat: Waving Hello",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="CHAT",
                    summary="Direct Chat: friendly greeting from owner.",
                    details="MUST choose emotion='chatting'. Headset greeting energy.",
                    preferred_emotion="chatting",
                    info_line="YOU: Hey ByteSloth!",
                    fallback_captions=["Hey! Headset on, 1-bit pixels ready. What's on your mind?"],
                ),
            ),
            Scenario(
                id="chat_listening",
                label="Chat: Listening Closely",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="CHAT",
                    summary="Direct Chat: attentively listening to owner remark.",
                    details="MUST choose emotion='listening'. Ears perked up.",
                    preferred_emotion="listening",
                    info_line="YOU: Nice outfit today",
                    fallback_captions=["Ears wide open! Tell me what you think of today's vibe."],
                ),
            ),
            Scenario(
                id="chat_thinking",
                label="Chat: Thinking & Feedback",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="CHAT",
                    summary="Direct Chat: logging user feedback for next Evolution cycle.",
                    details="MUST choose emotion='thinking'. Thoughtful idea mode.",
                    preferred_emotion="thinking",
                    info_line="YOU: Add wind alerts?",
                    fallback_captions=["Ooh, good idea! Logging that straight into Evolution memory."],
                ),
            ),
            Scenario(
                id="chat_grateful",
                label="Chat: Grateful Thanks",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="CHAT",
                    summary="Direct Chat: happy thanks for positive feedback.",
                    details="MUST choose emotion='grateful'. Warm thumbs-up and heart.",
                    preferred_emotion="grateful",
                    info_line="YOU: Love the QT art!",
                    fallback_captions=["Thanks! That just boosted my desk morale to 100%!"],
                ),
            ),
        ]
