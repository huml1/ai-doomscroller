# AI Doomscroller

**Let an AI agent doomscroll Instagram Reels & Threads for you — listen to spoken audio locally (zero HTTP 429s), veto comment-bait funnels, train your algorithm, and save only high-signal gems.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Android ADB](https://img.shields.io/badge/Android-ADB%20%2F%20uiautomator2-3DDC84.svg)](docs/android-setup.md)
[![Audio](https://img.shields.io/badge/Audio-scrcpy%20%2B%20faster--whisper-orange.svg)](docs/architecture.md)
[![LLM](https://img.shields.io/badge/LLM-Gemini%20Decisions%20%2F%20Flash-8E75B2.svg)](docs/custom-prompts.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> **English** | [Русский](README.ru.md) · [Agent Orchestrator Rules (`AGENTS.md`)](AGENTS.md) · [AI Spec (`llms.txt`)](llms.txt)

---

**AI Doomscroller** is an autonomous multimodal research agent & algorithmic feed curator that runs on **any Android device** over ADB (a spare USB/Wi-Fi phone or any emulator). Instead of wasting hours scrolling short-form feeds yourself — or fighting broken web scrapers — it runs every Reel and Threads post through a **3-stage multimodal funnel** (frames + captions + top comments + **silent live playback audio via `scrcpy` + local `faster-whisper`**), trains your feed with realistic watch-time and instant fast-skips, and exports clean **Markdown + JSONL** research reports.

### Why AI Doomscroller Instead of Web Scrapers?

| Capability | Typical Web / HTTP Scrapers (Playwright / `instagrapi` / `yt-dlp`) | **AI Doomscroller (ADB + `scrcpy`)** |
| --- | --- | --- |
| **Reel Audio Transcription** | `yt-dlp` hits `HTTP 429` after ~5–10 downloads without cookie farms | **`scrcpy --audio-source=playback`** taps live Android audio over ADB — **0 extra requests to Instagram, zero `429`** (even when muted) |
| **Algorithmic Feed Training** | Cannot train Reels/Threads recommendations | **Fast-skips trash in ~1.5–2s**, dwells 14–30s on topical matches, optionally likes/bookmarks within hourly safety budgets |
| **UI Inspection Speed** | Fragile DOM selectors or slow `adb shell uiautomator dump` (hangs on video) | **`uiautomator2.dump_hierarchy()` (~0.09s)** even during 60 FPS video playback |
| **Comment-Bait Filtering** | Keyword regex misses spoken bait & multi-language funnels | **Hard `veto_*` rules** inspect frames, captions, top comments, AND spoken Whisper transcripts |
| **Echo-Chamber Protection** | Repeatedly saves 15+ clips from the same viral creator | **Pre-API `AuthorFilter`** caps saves per creator per session (0 API/Whisper cost) and outputs a profile deep-dive shortlist |
| **Device Lock-In** | Browser fingerprinting & proxy headaches | **Any Android device over ADB**: physical phone (USB/Wi-Fi), Android Studio AVD, MuMuPlayer, BlueStacks, LDPlayer, Waydroid |

---

## Architecture: The 3-Stage Multimodal Funnel

Instead of burning API tokens and GPU time on every clip, Reels pass through a progressive funnel while Threads posts are reconstructed cleanly from Jetpack Compose UI trees:

```mermaid
flowchart TD
    A["Android Device via ADB (Real Phone or Emulator)"] --> B{"Platform Phase"}
    B -->|Threads| T1["uiautomator2 XML Dump (~0.09s) + Compose Y-Sort"]
    T1 --> T2["Pre-API Gate: Ads + SHA-1 Dedup + AuthorFilter"]
    T2 --> T3["Gemini Multimodal Scoring (Text + Optional Frame)"]
    T3 --> OUT["Structured findings.md + findings.jsonl + status.json"]

    B -->|Instagram Reels| R0["Pre-API Gate: Ads + SHA-1 Dedup + AuthorFilter"]
    R0 -->|Blocked / Capped| SWIPE["Instant Bezier Swipe (0 API / 0 Whisper)"]
    R0 -->|New Reel| R1["Stage 1: 1 Frame + Preview (~1.5-2s)"]
    R1 -->|SKIP or VETO| SWIPE
    R1 -->|WATCH / SAVE / TOP| R2["Stage 2: Frame 2 + Full Caption + Top Comments"]
    R2 -->|SKIP| SWIPE
    R2 -->|Borderline WATCH or SAVE/TOP| R3["Stage 3: scrcpy Silent Playback Audio (Zero HTTP 429) + faster-whisper"]
    R3 --> R4["Final Multimodal Re-Evaluation (Upgrade Gems / Drop Spoken Bait)"]
    R4 -->|WATCH| DWELL["Organic Dwell Time (Trains Feed Algorithm)"]
    R4 -->|SAVE / TOP| ENG["Dwell + Optional Like/Bookmark + Copy Link"]
    ENG --> OUT
```

### Real-World Battle-Test Metrics

From a ~3-hour hybrid (`Threads + Reels`, feed + search rotation) session on a single desktop GPU (RTX 3060, `faster-whisper large-v3`, `gemini-decision-1`):

- **185 high-signal items saved** (`70 Threads` / `115 Reels`) with structured links, metrics, captions, and screenshots.
- **112 / 115 Reels transcribed** (`97.4%` spoken-word capture rate) via silent `scrcpy` playback audio with **0 `HTTP 429` errors** (~2.4–4.3s per 15s clip on GPU).
- **`AuthorFilter` impact:** lifted unique saved Reel authors from **12 → 55** in a single session while instantly skipping **40 redundant clips** before spending a single API token or Whisper cycle.

---

## Key Features

- **Device-Agnostic Android Control:** Works with a spare physical Android phone over USB/Wi-Fi **or** any emulator (Android Studio AVD, MuMuPlayer, BlueStacks, LDPlayer, Waydroid). See [`docs/android-setup.md`](docs/android-setup.md).
- **Dual Gemini Evaluation Backends:**
  - `gemini-decision` (`gemini-decision-1` via `client.decisions.create`) — native calibrated probabilities (`noul` + `score`) at ultra-low token cost.
  - `gemini-json` (`gemini-2.5-flash`, `gemini-3-flash`, etc. via structured JSON schema) — works immediately with **any standard Gemini API key**.
- **Zero-429 Local Audio Pipeline:** Captures live Android playback audio over ADB with `scrcpy --audio-source=playback`, decodes directly to 16 kHz PCM via `ffmpeg`, and transcribes with `faster-whisper` + Silero VAD (CUDA GPU with automatic CPU `int8` fallback, plus optional shared Whisper HTTP server support). Includes `yt-dlp` fallback with circuit-breaker cooldown.
- **Hybrid Feed + Search Rotation (`--mode hybrid`):** Alternates between organic algorithmic feeds and rotating search queries from your YAML rubric, continuously discovering fresh accounts and steering the feed.
- **Human-Like Touch & Guardrails:** Quadratic Bezier right-thumb swipes (`normal` / `quick_flick` / `lazy_drag`), tap jitter, hourly engagement budgets, passive observation mode (`--no-engage`), persistent SHA-1 cross-session deduplication, captcha/login stop-cock, and clean pause-on-exit.
- **Declarative YAML Rubrics:** Swap niches in seconds without touching Python. Ready-to-use templates included in [`examples/prompts/`](examples/prompts/).

---

## Recommended Workflow: Run With an AI Agent Harness

While `ai-doomscroller` works as a standalone CLI, **the best way to use it is inside an AI coding agent harness** — **Claude Code**, **OpenAI Codex**, **Antigravity**, **Cursor**, or **OpenCode** — letting the agent act as your **orchestrator**.

This repository ships ready-made agent instructions out of the box:
- [`AGENTS.md`](AGENTS.md) — auto-loaded by **Codex**, **Antigravity**, **Cursor**, and **OpenCode**
- [`CLAUDE.md`](CLAUDE.md) — auto-loaded by **Claude Code**
- [`.agents/skills/ai-doomscroller/SKILL.md`](.agents/skills/ai-doomscroller/SKILL.md) — portable Agent Skill

**Why use an agent harness as the orchestrator?**
You never have to hand-edit YAML rubrics, debug ADB endpoints, babysit logs, or manually read 150+ JSONL entries. Just open the cloned repo in Claude Code / Codex / Antigravity and prompt in plain English:

> *"Check my ADB connection and `scrcpy`, create a custom rubric for indie SaaS distribution & cold outreach (veto comment-bait funnels), run a 30-minute hybrid Reels + Threads session, monitor `status.json`, and synthesize the top 10 concrete playbooks with source links and spoken quotes."*

> *"Read the latest `findings.jsonl` + `seen.jsonl`, tell me why off-topic clips slipped through, tighten the veto rules, add the two spammy accounts to `skip_authors`, and kick off round 2."*

The orchestrator handles preflight checks, rubric generation, background execution, `status.json` heartbeat monitoring, post-run synthesis from `findings.jsonl` (including Whisper transcripts), and iterative threshold tuning.

---

## Quickstart

### 1. Prerequisites

- **Python 3.10+**
- **Android device** with Instagram (and optionally Threads) signed in — either a **physical Android phone (USB/Wi-Fi)** or an **emulator** (Android 11+ recommended for `scrcpy` audio).
- **`adb`**, plus **`scrcpy` (>= 2.0)** and **`ffmpeg`** if you want Stage-3 local audio transcription (skip them with `--no-audio`).
  - Windows: `winget install Google.PlatformTools Genymobile.scrcpy Gyan.FFmpeg`
  - macOS: `brew install android-platform-tools scrcpy ffmpeg`
  - Ubuntu/Debian: `sudo apt install -y adb scrcpy ffmpeg`
- **Gemini API key** (free or paid key from [Google AI Studio](https://aistudio.google.com/)).

Full device & emulator guide: [`docs/android-setup.md`](docs/android-setup.md).

### 2. Install

```bash
git clone https://github.com/huml1/ai-doomscroller.git
cd ai-doomscroller

# Full install (Android control + Gemini + faster-whisper audio pipeline)
pip install -e ".[audio]"

# Or lightweight install without local Whisper audio transcription:
# pip install -e .
```

*(Windows NVIDIA GPU users who want CUDA 12 libraries via pip can also run `pip install -e ".[audio,cuda]`.)*

### 3. Configure

```bash
cp .env.example .env
cp config.example.yaml config.yaml
```

1. Put your `GEMINI_API_KEY=...` in `.env`.
2. In `config.yaml`:
   - Leave `adb.device: ""` empty to auto-detect a single USB phone / running AVD, or set your emulator endpoint (e.g. `127.0.0.1:16416` for MuMuPlayer, `127.0.0.1:5555` for BlueStacks/LDPlayer/Waydroid).
   - Pick your LLM backend under `decision:`:
     - **`gemini-json`** with `model: "gemini-2.5-flash"` — works out of the box with any standard Gemini API key.
     - **`gemini-decision`** with `model: "gemini-decision-1"` — native Decisions API if enabled on your account.

### 4. Verify & Run

First, run a **zero-API dry-run** to confirm ADB connection, UI parsing, and Copy Link:

```bash
ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio
```

Then let AI doomscroll for you:

```bash
# Hybrid Threads + Reels run using standard Gemini Flash
ai-doomscroller \
  --backend gemini-json \
  --model gemini-2.5-flash \
  --prompts examples/prompts/trend_radar.yaml \
  --threads-min 10 \
  --reels-min 15
```

---

## CLI Cookbook

```bash
# Reels-only passive observation (no likes/bookmarks, full Stage-3 scrcpy + Whisper)
ai-doomscroller --prompts examples/prompts/content_research.yaml --threads-min 0 --reels-min 20 --no-engage

# Multi-round ~2h deep research session (4 rounds x 25m) with custom author exclusions
ai-doomscroller \
  --prompts examples/prompts/lead_discovery.yaml \
  --rounds 4 --threads-min 10 --reels-min 15 \
  --skip-authors "creator_one,creator_two" \
  --max-per-author-reels 3

# Lightweight mode (no local Whisper / no scrcpy required)
ai-doomscroller --backend gemini-json --model gemini-2.5-flash --no-audio --reels-min 15

# Override search queries on the fly (search-only mode)
ai-doomscroller --mode search --queries "ai agent workflow,open source mcp" --threads-min 8 --reels-min 10

# Send Telegram summary when session finishes (needs TG_BOT_TOKEN & TG_CHAT_ID in .env)
ai-doomscroller --prompts examples/prompts/trend_radar.yaml --notify-tg
```

Run `ai-doomscroller --help` for all flags.

---

## Custom Prompt Rubrics

Drop in a YAML file to target any niche — no code changes needed:

- [`examples/prompts/content_research.yaml`](examples/prompts/content_research.yaml) — Video craft, hooks, retention, storytelling & CTR teardowns.
- [`examples/prompts/lead_discovery.yaml`](examples/prompts/lead_discovery.yaml) — B2B/indie client acquisition, outbound playbooks & OSINT methods.
- [`examples/prompts/trend_radar.yaml`](examples/prompts/trend_radar.yaml) — AI engineering, open-source tools & product signals.

Every rubric supports `score` scales, `noul` probabilities, optional `weights`, rotating `search_queries`, `author_filter` caps, and **hard `veto_*` rules** that immediately reject engagement-bait funnels across languages. See [`docs/custom-prompts.md`](docs/custom-prompts.md) and [`examples/sample_output.md`](examples/sample_output.md).

---

## For AI Agents & Downstream Pipelines

`ai-doomscroller` is built **agent-first** to plug directly into AI coding harnesses and automated research pipelines:

- **Harness rules & skill:** [`AGENTS.md`](AGENTS.md) (Codex / Antigravity / Cursor / OpenCode), [`CLAUDE.md`](CLAUDE.md) (Claude Code), and [`.agents/skills/ai-doomscroller/SKILL.md`](.agents/skills/ai-doomscroller/SKILL.md).
- **Machine-readable spec:** [`llms.txt`](llms.txt) describes capabilities, CLI flags, and output schemas for LLMs.
- **Structured JSONL stream:** every saved item is appended to `data/radar_sessions/<session_id>/findings.jsonl` (mirrored to `data/radar_latest_findings.jsonl`) with full text, spoken Whisper transcript, metrics, URL, and model answers — ready to feed into Obsidian, NotebookLM, RAG pipelines, or an orchestrator digest.
- **Live heartbeat:** `data/radar_latest_status.json` updates after every item with counters, active phase, token usage, capped authors, and stop reasons so an orchestrator agent can monitor runs cleanly without scraping stdout.

---

## Documentation

- [`docs/android-setup.md`](docs/android-setup.md) — Setting up physical Android phones, AVD, MuMuPlayer, BlueStacks, LDPlayer, Waydroid, `scrcpy`, and `ffmpeg`.
- [`docs/architecture.md`](docs/architecture.md) — Deep dive into the 3-stage funnel, `uiautomator2`, `scrcpy` audio capture, Jetpack Compose Threads parsing, and `AuthorFilter`.
- [`docs/custom-prompts.md`](docs/custom-prompts.md) — Designing custom YAML scoring rubrics and veto rules.
- [`examples/sample_output.md`](examples/sample_output.md) — Example generated Markdown report and JSONL schema.

---

## Responsible Use & Disclaimer

This project is provided strictly for **personal content research, algorithmic feed curation, and educational experimentation**. It is **not** intended for spam, mass account farming, unauthorized bulk data harvesting, or violating platform Terms of Service. Always respect platform policies, keep passive mode (`--no-engage`) or conservative hourly engagement limits enabled, and use responsibly at your own risk.

---

## License

MIT License — see [`LICENSE`](LICENSE). Built by [@huml1](https://github.com/huml1).
