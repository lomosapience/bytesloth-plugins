# Breaking Tech & Security Radar (`tech_radar`)

High-signal radar that stays completely silent during routine tech chatter and wakes ByteSloth **only** when something industry-shaking hits:
- **Critical Vulnerabilities / 0-Days:** Log4Shell-scale RCEs, actively exploited CVEs (optionally cross-checked against CISA KEV), and emergency patch alerts.
- **Major AI Releases:** Flagship model launches (GPT, Claude, Gemini, Gemma, Llama, Qwen, DeepSeek, open-weights drops).

## Free Keyless Data Sources
1. **Hacker News Algolia Front Page:** `https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30`
2. **Official AI RSS Feeds:** OpenAI News, Google AI Blog, Hugging Face Blog
3. **Security Breaking RSS:** The Hacker News + on-demand **CISA KEV** JSON verification only when a CVE ID is mentioned
4. **Optional LLM Importance Triage:** Uses ByteSloth's existing configured `ModelRouter` chain (local Ollama, Gemini, OpenRouter) to score top candidates `1–10` and only alert at `>= llm_min_score` (default `8`), with strict heuristic fallback when offline.
