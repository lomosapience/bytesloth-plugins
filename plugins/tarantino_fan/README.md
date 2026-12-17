# Tarantino Cinema Club (`tarantino_fan`)

Low-noise, high-personality pop-culture plugin for ByteSloth featuring **9 animated 1-bit e-ink Tarantino sloth outfits**, daily zero-network curated drops (quotes, deep-cut trivia, iconic vinyl soundtracks), verified film anniversaries/birthdays, optional low-noise RSS news watch, and optional local LLM flavor lines.

## 9 Animated 1-Bit Outfits (`100x102`, 4 frames each)

| Mood Key | Sprite Folder | Outfit |
| --- | --- | --- |
| `default` | `idle_coffee` | Base / Idle sloth in hoodie holding diner coffee mug |
| `pulp_fiction` | `pulp_fiction` | Vincent Vega: black suit, dark shades, glowing briefcase |
| `kill_bill` | `kill_bill` | The Bride: striped tracksuit, headband, wooden sword |
| `reservoir_dogs` | `reservoir_dogs` | Strutting in black suit, skinny tie, dark shades |
| `hollywood_1969` | `hollywood_1969` | Cliff Booth: Hawaiian shirt, white tee, aviator shades |
| `inglourious` | `inglourious` | Tweed coat, flat cap, mustache, clipboard |
| `django` | `django` | Cowboy hat, shades, western jacket, lasso |
| `jackie_brown` | `jackie_brown` | Flight attendant uniform, cap, handbag |
| `director_qt` | `director_qt` | Red Apple cap, director jacket, ByteSloth clapperboard |

## Behavior
- **Zero-Network Daily Drops (`daily_drop_time: "18:00"`):** Cycles cleanly through quotes, deep-cut trivia, and vinyl soundtracks from `data/curated_pack.json` with persistent anti-repeat tracking in `./data/tarantino_fan_state.json`.
- **Anniversaries & Birthday (`enable_anniversaries: true`):** Celebrates Quentin Tarantino's birthday (Mar 27) and classic film release dates.
- **Optional News Watch (`enable_news_watch: false`):** Quiet by default; enable with custom RSS URLs for major verified film announcements.
- **Optional LLM Flavor (`enable_llm_flavor: false`):** Uses ByteSloth's configured `ModelRouter` chain with offline fallback.
