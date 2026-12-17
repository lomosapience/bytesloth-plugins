# Direct Chat (`direct_chat`)

Real-time two-way interaction plugin for ByteSloth — send messages, outfit remarks, or evolution ideas from the **Direct Chat** Admin Dashboard tab, `POST /api/chat`, or optional outbound long-polling **Telegram Bot** (`getUpdates`, zero open inbound ports).

## Features
- **Channel-Agnostic Core (`channels.py`):** `WebAdminChannel` (enabled by default) + zero-dependency outbound `TelegramChannel` (disabled by default, fail-closed `allowed_chat_ids` allowlist, token loaded strictly from `BYTESLOTH_TG_TOKEN` env var).
- **Immediate 250x122 E-Ink Overlay:** Replies appear immediately with matching 4-frame animated 1-bit chat sprites (`chatting`, `listening`, `thinking`, `grateful`) for `eink_display_duration_min` minutes (default `15`).
- **Immutable State Snapshot & Delta Tracking:** Every saved turn in `./data/direct_chat_history.jsonl` (rotated at `max_stored_messages: 500`) records `state_before` and `state_after`, passed to both the LLM prompt and Evolution signals (`get_evolution_signals(since=...)`).
- **Graceful Offline Fallback:** Works cleanly when the Pi 5 / cloud LLM is unreachable (`offline_queued: true`) and queues feedback for future Evolution cycles.
