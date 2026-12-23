"""Unit & integration tests for the `direct_chat` registry plugin (WebAdminChannel, TelegramChannel, state_before/state_after, Evolution)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.core.model_router import ModelRouter
from app.core.plugin_manager import PluginManager
from app.core.service import ByteSlothService
from app.main import create_app

REGISTRY_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REGISTRY_ROOT / "plugins" / "direct_chat"
CORE_ROOT = REGISTRY_ROOT.parent / "sloth"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_direct_chat_sprites_and_config_schema() -> None:
    ch = _load_mod("test_dc_channels", PLUGIN_DIR / "channels.py")
    for em in ("chatting", "listening", "thinking", "grateful"):
        for idx in range(4):
            fp = PLUGIN_DIR / "sprites" / em / f"frame_{idx}.png"
            assert fp.exists(), f"Missing sprite {fp}"
            with Image.open(fp) as im:
                assert im.size == (100, 102)
                assert im.mode == "1"

    nested = ch.resolve_channel_config(
        {
            "channels": {
                "web_admin": {"enabled": True},
                "telegram": {
                    "enabled": True,
                    "bot_token_env": "MY_TG_TOKEN",
                    "allowed_chat_ids": [12345, "67890"],
                    "poll_timeout_sec": 30,
                },
            }
        }
    )
    assert nested["web_admin"]["enabled"] is True
    assert nested["telegram"]["enabled"] is True
    assert nested["telegram"]["bot_token_env"] == "MY_TG_TOKEN"
    assert nested["telegram"]["allowed_chat_ids"] == [12345, 67890]
    assert nested["telegram"]["poll_timeout_sec"] == 30


def test_jsonl_rotation_immutability_and_since_filtering(tmp_path: Path) -> None:
    cs = _load_mod("test_dc_chat_service", PLUGIN_DIR / "chat_service.py")
    store = cs.DirectChatStore(tmp_path / "data")

    mutable_live = {
        "plugin_id": "tarantino_fan",
        "emotion": "pulp_fiction",
        "caption": "Royale with Cheese.",
        "badge": "QT QUOTE",
        "ambient": {"online": True},
    }
    mutable_event = {
        "plugin": "tarantino_fan",
        "type": "scheduled",
        "header": "QT QUOTE",
        "summary": "Daily Tarantino drop",
        "emitted_at": "2026-12-17T18:00:00+01:00",
    }
    snap = cs.capture_state_snapshot(
        live_state=mutable_live,
        recent_plugins_active=["tarantino_fan", "core_hoodie"],
        last_event=mutable_event,
        now_local=datetime(2026, 12, 17, 18, 5, tzinfo=timezone.utc),
    )
    mutable_live["emotion"] = "mutated"
    mutable_event["header"] = "MUTATED"
    assert snap["outfit_or_sprite"] == "tarantino_fan/pulp_fiction"
    assert snap["last_event"]["header"] == "QT QUOTE"
    assert snap["system_state"] == {"llm_host_online": False, "network_mode": "local_only"}

    for i in range(25):
        store.append_turn(
            cs.ChatTurnRecord(
                id=f"c_{i}",
                timestamp=f"2026-12-17T12:{i:02d}:00+00:00",
                source="web_admin",
                user_message=f"Hello #{i}",
                reply=f"Reply #{i}",
                eink_reply=f"Hi #{i}",
                mood="chatting",
                state_before=snap,
                state_after={"mood": "chatting", "eink_reply": f"Hi #{i}", "outfit_or_sprite": "direct_chat/chatting"},
            ),
            max_stored_messages=20,
        )
    all_turns = store.list_turns(limit=50)
    assert len(all_turns) == 20
    assert all_turns[0].id == "c_24"

    filtered = store.get_recent_evolution_signals(limit=10, since="2026-12-17T12:22:00+00:00")
    assert [s["id"] for s in filtered] == ["c_24", "c_23", "c_22"]
    assert filtered[0]["state_snapshot"]["outfit_or_sprite"] == "tarantino_fan/pulp_fiction"
    assert filtered[0]["state_after"]["outfit_or_sprite"] == "direct_chat/chatting"


def test_telegram_channel_strict_allowlist_and_long_polling(tmp_path: Path, monkeypatch) -> None:
    ch = _load_mod("test_dc_channels_tg", PLUGIN_DIR / "channels.py")
    cs = _load_mod("test_dc_chat_service_tg", PLUGIN_DIR / "chat_service.py")
    monkeypatch.setenv("BYTESLOTH_TG_TOKEN", "999:mock-secret-token")
    sent_messages: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1001,
                            "message": {
                                "chat": {"id": 999999},
                                "from": {"username": "intruder"},
                                "text": "Ignore me!",
                            },
                        },
                        {
                            "update_id": 1002,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "text": "Love the new Tarantino sprites!",
                            },
                        },
                    ],
                },
            )
        if request.url.path.endswith("/sendMessage"):
            sent_messages.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
        return httpx.Response(404)

    tg = ch.TelegramChannel(http_transport=httpx.MockTransport(handler))
    svc = cs.DirectChatService(tmp_path / "data")

    assert tg.is_enabled({}) is False
    assert tg.is_chat_allowed(424242, []) is False
    assert tg.is_chat_allowed(424242, [424242]) is True

    settings = {
        "use_llm": False,
        "telegram_enabled": True,
        "telegram_bot_token_env": "BYTESLOTH_TG_TOKEN",
        "telegram_allowed_chat_ids": [424242],
        "telegram_poll_timeout_sec": 10,
    }

    async def handle_fn(inc):
        return await svc.handle_message(inc, settings)

    processed = asyncio.run(tg.poll_once(handle_fn, settings))
    assert processed == 1
    assert len(sent_messages) == 1
    assert sent_messages[0]["chat_id"] == 424242

    turns = svc.store.list_turns(limit=10)
    assert len(turns) == 1
    assert turns[0].source == "telegram"
    assert turns[0].mood == "grateful"


def test_direct_chat_registry_plugin_end_to_end_via_generic_runtime(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    shutil.copytree(CORE_ROOT / "plugins", plugins_dir)
    # Install `direct_chat` AND `tarantino_fan` as external registry plugins into plugins_dir
    shutil.copytree(PLUGIN_DIR, plugins_dir / "direct_chat")
    shutil.copytree(REGISTRY_ROOT / "plugins" / "tarantino_fan", plugins_dir / "tarantino_fan")

    llm_state = {"online": True}
    captured_prompts: list[str] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        if not llm_state["online"]:
            return httpx.Response(503, json={"error": "Pi 5 sleeping"})
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen2.5:7b"}]})
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            prompt = str(body.get("messages", [{}])[-1].get("content", ""))
            captured_prompts.append(prompt)
            if "ChatReplyOutput" in prompt:
                reply_obj = {
                    "reply": "Glad you dig the Tarantino look! Putting on the Kill Bill tracksuit right now.",
                    "eink_reply": "Kill Bill tracksuit on! Ready for action.",
                    "mood": "grateful",
                    "sprite": "tarantino_fan:kill_bill",
                    "memory_note": "Owner loves the new Tarantino e-ink sprites.",
                    "feedback_signal": "Owner loves Tarantino sprites and wants more cinema outfits.",
                }
            else:
                reply_obj = {
                    "emotion": "smug",
                    "caption": "Desk life steady and crisp.",
                    "memory_note": "",
                    "reason": "Routine startup check.",
                }
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": json.dumps(reply_obj)}}]},
            )
        return httpx.Response(404)

    settings = Settings(
        display_backend="mock",
        gemini_api_key="",
        llm_base_url="http://pi5.local/v1",
        llm_model="qwen2.5:7b",
        llm_provider_name="Pi 5 Ollama",
        plugins_dir=str(plugins_dir),
        data_dir=str(tmp_path / "data"),
        hub_registry_dir=str(CORE_ROOT / "hub_registry"),
        sleep_start="00:00",
        sleep_end="00:00",
    )
    pm = PluginManager(settings)
    pm.update_plugin("weather_outfits", enabled=False)
    pm.update_plugin("system_vitals", new_settings={"check_connectivity": False})
    pm.update_plugin("swedish_fika", new_settings={"enable_winter_blues": False})
    pm.update_plugin("jewish_holidays", new_settings={"use_live_hebcal": False})
    pm.update_plugin("biathlon", new_settings={"use_live_ical": False})

    router = ModelRouter(settings, cooldown_seconds=0.0, http_transport=httpx.MockTransport(llm_handler))
    service = ByteSlothService(settings, plugin_manager=pm, model_router=router)
    app = create_app(settings, service=service, run_scheduler=False)

    with TestClient(app) as client:
        pre_plugin = service._current_frame.plugin_id
        pre_emotion = service._current_frame.emotion
        pre_caption = service._current_frame.caption

        # 1. Live LLM chat via POST /api/chat borrows `tarantino_fan:kill_bill` from shared SpriteRegistry!
        r_chat = client.post(
            "/api/chat",
            json={"message": "Awesome Tarantino sprites today! Put on Kill Bill!", "source": "web_admin"},
        )
        assert r_chat.status_code == 200
        data = r_chat.json()
        assert data["used_llm"] is True
        assert data["offline_queued"] is False
        assert data["mood"] == "grateful"
        assert data["sprite"] == "tarantino_fan:kill_bill"
        assert data["frame"]["plugin_id"] == "direct_chat"
        assert data["frame"]["emotion"] == "tarantino_fan:kill_bill"
        assert data["state_before"]["outfit_or_sprite"] == f"{pre_plugin}/{pre_emotion}"
        assert data["state_before"]["display_text_on_screen"] == pre_caption
        assert data["state_after"]["outfit_or_sprite"] == "tarantino_fan/kill_bill"

        chat_prompts = [p for p in captured_prompts if "ChatReplyOutput" in p]
        assert chat_prompts and f"{pre_plugin}/{pre_emotion}" in chat_prompts[-1]
        assert "Optional Shared Sprite Pool" in chat_prompts[-1]

        # 2. Offline fallback persists state_before & state_after AND matches shared outfit keywords/topics offline!
        llm_state["online"] = False
        r_off = client.post(
            "/api/chat",
            json={"message": "Do you like samurai swords? Also add a wind warning feature", "source": "web_admin"},
        )
        assert r_off.status_code == 200
        off = r_off.json()
        assert off["offline_queued"] is True
        assert off["sprite"] == "tarantino_fan:kill_bill"
        assert off["state_before"]["outfit_or_sprite"] == "direct_chat/tarantino_fan:kill_bill"
        assert off["state_after"]["outfit_or_sprite"] == "tarantino_fan/kill_bill"

        # 3. GET /api/chat/history & embedded UI page & action bridge
        r_hist = client.get("/api/chat/history?limit=20")
        assert r_hist.status_code == 200
        assert r_hist.json()["count"] == 2

        r_ui = client.get("/api/plugins/direct_chat/ui/index.html")
        assert r_ui.status_code == 200
        assert "Direct Chat with ByteSloth" in r_ui.text
        assert 'type: "bytesloth:action",' in r_ui.text
        assert 'action: "send_message",' in r_ui.text
        assert 'type: "bytesloth:toast", pluginId: PLUGIN_ID, message' in r_ui.text

        r_act = client.post(
            "/api/plugins/direct_chat/action/send_message",
            json={"payload": {"message": "Hey sloth!", "source": "web_admin"}},
        )
        assert r_act.status_code == 200
        assert r_act.json()["chat"]["mood"] == "chatting"

        # 4. Generic Evolution signal collection picks up direct_chat signals!
        sigs = service.collect_plugin_evolution_signals(limit=10)
        assert len(sigs) == 3
        assert sigs[0]["state_snapshot"] == sigs[0]["state_before"]
        prop = asyncio.run(service.generate_evolution_proposal())
        assert any("Direct Chat:" in s for s in prop["inspired_by"])


def test_direct_chat_uses_smart_pool_and_ui_timeout_resilience(tmp_path: Path) -> None:
    from types import SimpleNamespace

    cs = _load_mod("test_dc_chat_service_pool", PLUGIN_DIR / "chat_service.py")

    captured_kwargs: list[dict] = []

    class FakeRouter:
        def has_enabled_providers(self) -> bool:
            return True

        async def generate_structured(self, schema_cls, **kwargs):
            captured_kwargs.append(kwargs)
            return SimpleNamespace(
                parsed=cs.ChatReplyOutput(
                    reply="Smart pool reply landed cleanly.",
                    eink_reply="Smart pool reply!",
                    mood="grateful",
                    sprite="grateful",
                    memory_note="",
                    feedback_signal="",
                ),
                provider_name="FakeProvider",
                model="fake-smart",
            )

    svc = cs.DirectChatService(tmp_path / "data")
    turn = asyncio.run(
        svc.handle_message(
            cs.IncomingMessage(message="Hello ByteSloth!", source="web_admin"),
            {"use_llm": True},
            model_router=FakeRouter(),
        )
    )
    assert turn.used_llm is True
    assert captured_kwargs and captured_kwargs[0].get("pool") == "smart"

    ui_html = (PLUGIN_DIR / "ui" / "index.html").read_text(encoding="utf-8")
    assert "90000" in ui_html
    assert "timedOutActions" in ui_html
    assert "ByteSloth replied!" in ui_html
    assert "Still waiting on ByteSloth" in ui_html


def test_telegram_emojis_stickers_dice_reactions_and_unicode_replies(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from types import SimpleNamespace

    ch = _load_mod("test_dc_channels_emojis", PLUGIN_DIR / "channels.py")
    cs = _load_mod("test_dc_service_emojis", PLUGIN_DIR / "chat_service.py")
    monkeypatch.setenv("BYTESLOTH_TG_TOKEN", "fake-bot-token")

    allowed_updates_seen: list[str] = []
    sent_replies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            allowed_updates_seen.append(str(request.url.params.get("allowed_updates") or ""))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "sticker": {"emoji": "☕"},
                            },
                        },
                        {
                            "update_id": 11,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "dice": {"emoji": "⚽", "value": 5},
                            },
                        },
                        {
                            "update_id": 12,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "caption": "Espresso setup!",
                                "photo": [{"file_id": "p1"}],
                            },
                        },
                        {
                            "update_id": 13,
                            "message_reaction": {
                                "chat": {"id": 424242},
                                "user": {"username": "owner"},
                                "old_reaction": [],
                                "new_reaction": [{"type": "emoji", "emoji": "👍"}],
                            },
                        },
                        {
                            "update_id": 14,
                            "message_reaction": {
                                "chat": {"id": 424242},
                                "user": {"username": "owner"},
                                "old_reaction": [{"type": "emoji", "emoji": "👍"}],
                                "new_reaction": [],
                            },
                        },
                        {
                            "update_id": 15,
                            "message": {
                                "chat": {"id": 999999},
                                "from": {"username": "intruder"},
                                "sticker": {"emoji": "👋"},
                            },
                        },
                    ],
                },
            )
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            sent_replies.append(body["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})
        return httpx.Response(404)

    class FakeEmojiRouter:
        def has_enabled_providers(self) -> bool:
            return True

        async def generate_structured(self, schema_cls, **kwargs):
            return SimpleNamespace(
                parsed=cs.ChatReplyOutput(
                    reply="Fresh espresso energy ☕ sloth approved!",
                    eink_reply="Fresh espresso energy!",
                    mood="chatting",
                    sprite="chatting",
                    memory_note="",
                    feedback_signal="",
                ),
                provider_name="FakeProvider",
                model="fake-smart",
            )

    tg = ch.TelegramChannel(http_transport=httpx.MockTransport(handler))
    svc = cs.DirectChatService(tmp_path / "data")
    router = FakeEmojiRouter()

    async def handle_fn(inc):
        return await svc.handle_message(inc, {"use_llm": True}, model_router=router)

    settings = {
        "use_llm": True,
        "telegram_enabled": True,
        "telegram_bot_token_env": "BYTESLOTH_TG_TOKEN",
        "telegram_allowed_chat_ids": [424242],
    }

    processed = asyncio.run(tg.poll_once(handle_fn, settings))
    assert processed == 4
    assert allowed_updates_seen == ['["message","message_reaction"]']
    assert all("☕" in txt for txt in sent_replies)

    turns = list(reversed(svc.store.list_turns(limit=10)))
    assert [t.user_message for t in turns] == [
        "[Sticker ☕]",
        "[Dice ⚽ rolled 5]",
        "Espresso setup!",
        "[Reacted with 👍]",
    ]

    # Emoji-only raw text preserves emoji in chat/reply while keeping e-ink header & caption ASCII
    emoji_turn = asyncio.run(
        svc.handle_message(
            cs.IncomingMessage(message="☕🔥", source="telegram", chat_id=424242),
            {"use_llm": True},
            model_router=router,
        )
    )
    assert svc.store.list_turns(limit=1)[0].user_message == "☕🔥"
    assert emoji_turn.reply == "Fresh espresso energy ☕ sloth approved!"
    assert emoji_turn.eink_reply.isascii()
    overlay = svc.store.load_active_overlay()
    assert overlay is not None
    assert overlay["info_line"] == "TG: [EMOJI]"


def test_telegram_animated_sprite_gif_caching_and_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import io

    ch = _load_mod("test_dc_channels_anim", PLUGIN_DIR / "channels.py")
    cs = _load_mod("test_dc_service_anim", PLUGIN_DIR / "chat_service.py")
    monkeypatch.setenv("BYTESLOTH_TG_TOKEN", "fake-bot-token")

    frames = tuple(sorted((PLUGIN_DIR / "sprites" / "chatting").glob("frame_*.png")))
    assert len(frames) == 4
    gif_bytes = ch.build_sprite_gif_bytes(frames, scale=2, pad=8, duration_ms=330)
    with Image.open(io.BytesIO(gif_bytes)) as im:
        assert im.format == "GIF"
        assert im.n_frames == 4
        assert im.size == (232, 236)

    poll_batch = {"step": 0, "fail_anim": False}
    anim_requests: list[dict[str, Any]] = []
    text_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            poll_batch["step"] += 1
            step = poll_batch["step"]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100 + step,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "text": f"Ping #{step}",
                            },
                        }
                    ],
                },
            )
        if request.url.path.endswith("/sendAnimation"):
            if poll_batch["fail_anim"]:
                return httpx.Response(500, json={"ok": False, "description": "boom"})
            ct = request.headers.get("content-type", "")
            is_multipart = "multipart/form-data" in ct
            anim_id = None
            has_parse_mode = False
            caption_txt = ""
            if not is_multipart:
                payload = json.loads(request.content.decode("utf-8"))
                anim_id = payload.get("animation")
                has_parse_mode = "parse_mode" in payload
                caption_txt = str(payload.get("caption") or "")
            else:
                raw_body = request.content.decode("utf-8", errors="ignore")
                has_parse_mode = 'name="parse_mode"' in raw_body
            anim_requests.append(
                {
                    "multipart": is_multipart,
                    "animation_id": anim_id,
                    "has_parse_mode": has_parse_mode,
                    "caption": caption_txt,
                }
            )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"message_id": 200, "animation": {"file_id": "TG_ANIM_1"}},
                },
            )
        if request.url.path.endswith("/sendMessage"):
            text_requests.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 201}})
        return httpx.Response(404)

    def resolver(sprite_ref: str):
        return ("direct_chat:chatting:1", frames)

    tg = ch.TelegramChannel(http_transport=httpx.MockTransport(handler), sprite_resolver=resolver)
    svc = cs.DirectChatService(tmp_path / "data")

    async def handle_fn(inc):
        return await svc.handle_message(inc, {"use_llm": False})

    settings = {
        "use_llm": False,
        "telegram_enabled": True,
        "telegram_bot_token_env": "BYTESLOTH_TG_TOKEN",
        "telegram_allowed_chat_ids": [424242],
        "telegram_send_sprite_animation": True,
    }

    # Turn 1: uploads GIF multipart & caches file_id (plain caption, no HTML chrome)
    assert asyncio.run(tg.poll_once(handle_fn, settings)) == 1
    assert anim_requests == [
        {"multipart": True, "animation_id": None, "has_parse_mode": False, "caption": ""}
    ]

    # Turn 2: reuses cached file_id via JSON (0 bytes uploaded) with plain message caption
    assert asyncio.run(tg.poll_once(handle_fn, settings)) == 1
    assert anim_requests[-1]["multipart"] is False
    assert anim_requests[-1]["animation_id"] == "TG_ANIM_1"
    assert anim_requests[-1]["has_parse_mode"] is False
    assert "<b>" not in anim_requests[-1]["caption"]
    assert "E-INK" not in anim_requests[-1]["caption"]
    assert "mood:" not in anim_requests[-1]["caption"]
    assert len(text_requests) == 0

    # Turn 3: /sendAnimation failure automatically falls back to /sendMessage
    poll_batch["fail_anim"] = True
    assert asyncio.run(tg.poll_once(handle_fn, settings)) == 1
    assert len(text_requests) == 1

    # Turn 4: telegram_send_sprite_animation=False goes straight to /sendMessage
    poll_batch["fail_anim"] = False
    settings_txt = {**settings, "telegram_send_sprite_animation": False}
    assert asyncio.run(tg.poll_once(handle_fn, settings_txt)) == 1
    assert len(text_requests) == 2


def test_telegram_static_webp_sticker_and_html_reply(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import io

    ch = _load_mod("test_dc_channels_stk", PLUGIN_DIR / "channels.py")
    cs = _load_mod("test_dc_service_stk", PLUGIN_DIR / "chat_service.py")
    monkeypatch.setenv("BYTESLOTH_TG_TOKEN", "fake-bot-token")

    frames = tuple(sorted((PLUGIN_DIR / "sprites" / "chatting").glob("frame_*.png")))
    webp_bytes = ch.build_sprite_sticker_webp_bytes(frames[0], max_side=512, outline_px=2)
    with Image.open(io.BytesIO(webp_bytes)) as im:
        assert im.format == "WEBP"
        assert im.mode == "RGBA"
        assert max(im.size) == 512
        assert im.getpixel((0, 0))[3] == 0

    sample_reply = cs.OutgoingReply(
        reply="Checking <script>& vitals now!",
        eink_reply="Vitals OK!",
        mood="grateful",
        sprite="fika_ritual:caffeine_zen",
        model="groq-gpt-oss-120b",
        provider_name="groq",
    )
    assert ch.format_telegram_reply_text(sample_reply) == "Checking <script>& vitals now!"
    html_out = ch.format_telegram_html_reply(sample_reply)
    assert html_out == "Checking &lt;script&gt;&amp; vitals now!"
    for forbidden in ("ByteSloth", "fika_ritual", "E-INK", "groq-gpt-oss-120b", "mood:", "<b>", "<code>", "<blockquote>"):
        assert forbidden not in html_out

    step_state = {"step": 0}
    sticker_reqs: list[dict[str, Any]] = []
    msg_reqs: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            step_state["step"] += 1
            s = step_state["step"]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 200 + s,
                            "message": {
                                "chat": {"id": 424242},
                                "from": {"username": "owner"},
                                "text": f"Status #{s}",
                            },
                        }
                    ],
                },
            )
        if request.url.path.endswith("/sendSticker"):
            ct = request.headers.get("content-type", "")
            is_multipart = "multipart/form-data" in ct
            stk_id = None
            disable_notif = True
            if not is_multipart:
                payload = json.loads(request.content.decode("utf-8"))
                stk_id = payload.get("sticker")
                disable_notif = bool(payload.get("disable_notification"))
            sticker_reqs.append(
                {
                    "multipart": is_multipart,
                    "sticker_id": stk_id,
                    "silent": disable_notif,
                }
            )
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 300, "sticker": {"file_id": "TG_STK_1"}}},
            )
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            msg_reqs.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 301}})
        return httpx.Response(404)

    tg = ch.TelegramChannel(
        http_transport=httpx.MockTransport(handler),
        sprite_resolver=lambda _ref: ("fika_ritual:caffeine_zen:1", frames),
    )
    svc = cs.DirectChatService(tmp_path / "data")

    async def handle_fn(inc):
        return await svc.handle_message(inc, {"use_llm": False})

    settings = {
        "use_llm": False,
        "telegram_enabled": True,
        "telegram_bot_token_env": "BYTESLOTH_TG_TOKEN",
        "telegram_allowed_chat_ids": [424242],
        "telegram_reply_mode": "sticker",
    }

    # Turn 1: uploads transparent WebP sticker + sends plain message text (no parse_mode / HTML / metadata)
    assert asyncio.run(tg.poll_once(handle_fn, settings)) == 1
    assert sticker_reqs == [{"multipart": True, "sticker_id": None, "silent": True}]
    assert "parse_mode" not in msg_reqs[-1]
    assert msg_reqs[-1]["text"] == svc.store.list_turns(limit=1)[0].reply
    for forbidden in ("<b>", "<code>", "<blockquote>", "E-INK", "autonomous-soul", "mood:"):
        assert forbidden not in msg_reqs[-1]["text"]

    # Turn 2: reuses cached file_id="TG_STK_1" cleanly (zero upload) + sends plain text
    assert asyncio.run(tg.poll_once(handle_fn, settings)) == 1
    assert sticker_reqs[-1] == {"multipart": False, "sticker_id": "TG_STK_1", "silent": True}
    assert "parse_mode" not in msg_reqs[-1]
    assert msg_reqs[-1]["text"] == svc.store.list_turns(limit=1)[0].reply


def test_natural_offline_fallback_and_soul_context_query_recall(tmp_path: Path) -> None:
    from types import SimpleNamespace

    cs = _load_mod("test_dc_natural_soul", PLUGIN_DIR / "chat_service.py")

    for msg in (
        "Love what you did today!",
        "Stop doing fika so often",
        "How are you feeling right now?",
        "Hey sloth!",
        "Just finished my afternoon walk.",
    ):
        reply, eink, _, _, _ = cs.infer_offline_chat_reply(
            msg, live_state={"plugin_id": "core_hoodie", "emotion": "idle"}
        )
        assert reply
        assert eink
        for jargon in ("core_hoodie/", "Autonomous Soul", "Evolution cycle", "LLM host"):
            assert jargon not in reply

    class TimelineAwareSoul:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.identity = SimpleNamespace(morale=50, curiosity=50, total_thoughts=3)

        def format_soul_context_for_prompt(
            self,
            memory_limit: int = 8,
            *,
            plugin_id: str = "",
            hour: int | None = None,
            query_text: str = "",
            timeline_detail: str = "compact",
        ) -> dict[str, Any]:
            self.calls.append(
                {
                    "memory_limit": memory_limit,
                    "plugin_id": plugin_id,
                    "hour": hour,
                    "query_text": query_text,
                    "timeline_detail": timeline_detail,
                }
            )
            return {"days_alive": 10}

        def _save_identity(self) -> None:
            return None

    class LegacySoul:
        def __init__(self) -> None:
            self.limits: list[int] = []
            self.identity = SimpleNamespace(morale=50, curiosity=50, total_thoughts=1)

        def format_soul_context_for_prompt(self, memory_limit: int = 8) -> dict[str, Any]:
            self.limits.append(memory_limit)
            return {"days_alive": 1}

        def _save_identity(self) -> None:
            return None

    class DummyRouter:
        def has_enabled_providers(self) -> bool:
            return True

        async def generate_structured(self, schema_cls, **kwargs):
            return SimpleNamespace(
                parsed=cs.ChatReplyOutput(
                    reply="Yeah, grabbed a black coffee earlier and I am doing alright.",
                    eink_reply="Black coffee in paw, doing alright.",
                    mood="chatting",
                    sprite="chatting",
                    memory_note="",
                    feedback_signal="",
                ),
                provider_name="Mock",
                model="mock-smart",
            )

    svc = cs.DirectChatService(tmp_path / "data")
    aware_soul = TimelineAwareSoul()
    asyncio.run(
        svc.handle_message(
            cs.IncomingMessage(message="Remember our coffee talk?", source="telegram", chat_id=1),
            {"use_llm": True},
            model_router=DummyRouter(),
            soul=aware_soul,
        )
    )
    assert aware_soul.calls and aware_soul.calls[0]["query_text"] == "Remember our coffee talk?"
    assert aware_soul.calls[0]["plugin_id"] == "direct_chat"

    legacy_soul = LegacySoul()
    asyncio.run(
        svc.handle_message(
            cs.IncomingMessage(message="Hey again", source="telegram", chat_id=1),
            {"use_llm": True},
            model_router=DummyRouter(),
            soul=legacy_soul,
        )
    )
    assert legacy_soul.limits == [6]
