# CLAUDE.md

This repository (`ai-doomscroller`) is built to be orchestrated by an AI coding agent harness (Claude Code, Codex, Antigravity, Cursor).

**Read and follow [`AGENTS.md`](AGENTS.md) as the primary orchestrator playbook** before running sessions or modifying rubrics.

## Quick Reference for Claude Code

- **Entrypoint:** `ai-doomscroller` (or `python -m ai_doomscroller`)
- **Core package:** `src/ai_doomscroller/` (`radar.py`, `adb_controller.py`, `threads_controller.py`, `decision_client.py`, `audio_transcriber.py`)
- **Rubrics:** `examples/prompts/` (copy/create custom topic rubrics under `prompts/` — do not overwrite templates unless asked)
- **Live telemetry (read this instead of scraping stdout):** `data/radar_latest_status.json`
- **Structured findings for synthesis:** `data/radar_sessions/<session_id>/findings.jsonl` (mirrored to `data/radar_latest_findings.jsonl`)
- **Machine-readable overview:** `llms.txt`

## Non-Negotiable Rules

1. Run a zero-API smoke test (`ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio`) on any new device/config before live runs.
2. Never print or commit `.env`, `GEMINI_API_KEY`, `TG_BOT_TOKEN`, `cookies.txt`, or `data/`.
3. Default to `--no-engage` unless the user explicitly asks to train their feed with likes/bookmarks.
4. Halt immediately and hand over to the user if `status.json` reports `stopped_blocker` (captcha/login/challenge) — never attempt to bypass verification screens.
5. After every session, read `findings.jsonl` (including Whisper `transcript` fields) and deliver a clustered, actionable Markdown synthesis + `capped_authors` shortlist.
