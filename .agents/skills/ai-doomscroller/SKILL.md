---
name: ai-doomscroller
description: Orchestrate autonomous Instagram Reels & Threads research and algorithmic feed curation via ai-doomscroller over Android ADB. Use when the user asks to research a topic on Reels/Threads, train their feed, author a custom YAML rubric, monitor a running doomscroller session, or synthesize findings.jsonl into an actionable digest.
---

# AI Doomscroller — Agent Orchestrator Skill

Operate `ai-doomscroller` end-to-end on behalf of the user so they only need to state *what* they want to research.

## Workflow

### 1. Preflight
- Verify ADB device: run `adb devices` (or check `adb.device` in `config.yaml`).
- Verify `.env` contains `GEMINI_API_KEY` (never print secret values) and `config.yaml` exists (copy from `config.example.yaml` if missing).
- Choose LLM backend:
  - `--backend gemini-json --model gemini-2.5-flash` (works with any standard Gemini API key)
  - `--backend gemini-decision --model gemini-decision-1` (native Decisions API)
- Verify `scrcpy` and `ffmpeg` exist on `PATH` for Stage-3 local audio transcription; otherwise pass `--no-audio`.
- On a first run on a new device, run:
  ```bash
  ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio
  ```

### 2. Author or Select a YAML Rubric
- Either pick a starter template in `examples/prompts/` (`content_research.yaml`, `lead_discovery.yaml`, `trend_radar.yaml`) or generate a tailored `prompts/<topic>.yaml` following `docs/custom-prompts.md`.
- Always include:
  - 1 `score` rubric (`0..3`) + 1–2 binary `noul` questions
  - At least 1 `veto_*` rule rejecting empty comment-bait funnels and off-topic noise
  - `search_queries` for `reels` and `threads` (for `--mode hybrid`)
  - `author_filter.max_saved_per_session` (`reels: 3`, `threads: 4`) to avoid echo chambers

### 3. Launch & Monitor via Heartbeat
- Default to `--no-engage` unless the user explicitly wants algorithmic feed training (likes/bookmarks).
- For cold accounts or topic switches, start with a short `--mode search` warm-up before long feed runs.
- Monitor `data/radar_latest_status.json` periodically instead of dumping stdout.
- If `status == "stopped_blocker"`, stop immediately and ask the user to handle verification inside Android (never attempt to bypass captchas or login challenges).

### 4. Synthesize Findings & Calibrate
- Read `data/radar_sessions/<session_id>/findings.jsonl` (includes `url`, `author`, `text`, Stage-3 Whisper `transcript`, `top_comments`, `metrics`, `score`, `reason`).
- Deliver a structured Markdown digest grouped by actionable takeaways/patterns with clickable source URLs and key spoken quotes.
- Report `author_filter.capped_authors` as candidates for dedicated profile deep-dives.
- Propose concrete `thresholds`, `veto_*`, or `--skip-authors` adjustments for the next run.
