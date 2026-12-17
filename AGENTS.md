# AGENTS.md — Orchestrator Operating Rules for `ai-doomscroller`

> This repository is designed to be operated by an **AI coding agent harness** (Claude Code, OpenAI Codex, Antigravity, Cursor, OpenCode, etc.) acting as an autonomous research orchestrator. Humans describe *what* they want to research in plain language; **you** handle environment checks, YAML rubric authoring, session execution, heartbeat monitoring, threshold calibration, and final insight synthesis.

---

## 1. Your Role as Orchestrator

Instead of making the user manually edit YAML configs, fight ADB ports, watch raw terminal logs, or read hundreds of JSONL rows, run the full loop for them:

1. **Preflight & Device Check** — verify Python deps, ADB device connection, `scrcpy`/`ffmpeg` (if audio enabled), and `.env` / `config.yaml`.
2. **Rubric Authoring** — translate the user's natural-language research goal into a tailored `prompts/<topic>.yaml` (with `score`, `noul`, hard `veto_*` filters, `search_queries`, and `author_filter`).
3. **Dry-Run Verification** — on a first-time setup or after selector/device changes, run a quick zero-API `--dry-run --test-copy-link` smoke test.
4. **Session Execution & Heartbeat Monitoring** — launch `ai-doomscroller`, monitor `data/radar_latest_status.json` (never dump raw verbose logs into chat), and react cleanly to stop conditions.
5. **Synthesis & Calibration** — read `data/radar_sessions/<session_id>/findings.jsonl`, synthesize a concise, structured research brief with links and spoken-word Whisper quotes, and suggest rubric/author-filter refinements for the next round.

---

## 2. Preflight Checklist (Run Before Every Live Session)

Before starting a live run (which spends Gemini API tokens):

1. **Check ADB device connectivity:**
   - Run `adb devices` (or the configured `adb.executable`).
   - Confirm exactly one online device (or confirm `adb.device` / `--device` is explicitly set).
2. **Check credentials & config:**
   - Ensure `.env` exists with `GEMINI_API_KEY` (never print or log the key value!).
   - If `config.yaml` does not exist yet, copy `config.example.yaml` to `config.yaml` and configure `adb.device` and `decision.backend` (`gemini-json` with `gemini-2.5-flash` for any standard Gemini API key, or `gemini-decision` with `gemini-decision-1` if enabled).
3. **Check Stage-3 audio prerequisites (unless `--no-audio`):**
   - Confirm `scrcpy` (>= 2.0) and `ffmpeg` are on `PATH` (or `audio_whisper.scrcpy_exe` is configured).
   - If either is missing and the user wants a fast start, run with `--no-audio` and tell them how to install `scrcpy` + `ffmpeg`.
4. **Verify first-time UI automation with zero API cost:**
   ```bash
   ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio
   ```

---

## 3. Authoring & Tuning Custom Rubrics (`prompts/*.yaml`)

When the user says *"research X on Reels and Threads"*, create a focused YAML file (e.g. `prompts/<topic>.yaml`, keeping `examples/prompts/` intact as clean templates):

- **Use 2–3 positive questions:** combine one `score` rubric (`0..3`) for depth/relevance with 1–2 binary `noul` checks for concrete proof/actionability.
- **Always include at least one `veto_*` rule** (especially `veto_comment_bait_or_slop` to kill *"comment WORD to get the link"* funnels across all languages — Stage 2 reads top comments and Stage 3 transcribes spoken audio, so this catches both text and spoken bait).
- **Set realistic `thresholds`:**
  - Leave a useful `WATCH` band between `skip_below` (~`0.25–0.35`) and `save_above` (~`0.50–0.60`) so the feed algorithm gets positive dwell signals on topical videos without flooding saved findings.
- **Populate `search_queries` (5–12 concise queries per platform)** so `--mode hybrid` can discover fresh accounts and pull the algorithmic feed back on-topic.
- **Keep `author_filter.max_saved_per_session` active** (default `reels: 3`, `threads: 4`) to prevent one prolific creator from monopolizing the session.

See [`docs/custom-prompts.md`](docs/custom-prompts.md) for the exact schema.

---

## 4. Cold-Account / Topic-Switch Warm-Up Rule

If the user is switching to a brand-new niche or starting on a fresh account:
- Do **not** immediately burn 60 minutes of API tokens on an off-topic cold feed.
- Either run a short `--mode search` slot first (e.g., `--mode search --threads-min 4 --reels-min 6`) **or** ask the user to watch ~3 target videos from Instagram Search first.
- Remember: **Threads and Instagram Reels maintain separate recommendation graphs** — warming up Reels does not automatically warm up Threads.

---

## 5. Launching & Monitoring Sessions

Run sessions cleanly in the background (or terminal) and **monitor progress via JSON heartbeat**, not by reading thousands of stdout lines:

- **Live status file:** `data/radar_latest_status.json`
  - Key fields: `status`, `current_round`, `total_rounds`, `current_phase`, `threads_seen`, `threads_saved`, `reels_seen`, `reels_saved`, `reels_transcribed`, `reels_audio_upgraded`, `reels_audio_dropped`, `tokens_used`, `elapsed_min`, `stop_reason`, `author_filter`.
- **Handling `stop_reason`:**
  - `stopped_blocker` (`captcha` / `login_required` / `suspicious activity`): **stop immediately** and notify the user to resolve it manually inside Android. Never attempt to bypass captchas or account challenges.
  - `stopped_quota`: report API quota/auth error and suggest switching model/key or waiting for TPM reset.
  - `stopped_vpn_off`: only triggered if `--check-android-vpn` was enabled; inform the user.

---

## 6. Post-Session Synthesis Protocol

After a session finishes (or on user request mid-session):

1. Read `data/radar_sessions/<session_id>/findings.jsonl` (preferred over `findings.md` because it contains structured fields: `platform`, `source`, `author`, `url`, `text`, `transcript`, `top_comments`, `likes`, `saves`, `score`, `reason`).
2. Synthesize a **concise, high-signal Markdown brief** tailored to the user's goal:
   - Group findings by **actionable patterns / insights / playbooks** (not a raw chronological dump).
   - Quote key spoken insights captured by Stage-3 Whisper (`transcript`) alongside direct source URLs.
   - Highlight the **`capped_authors` shortlist** from `status.json` (`author_filter.capped_authors`) as candidates for dedicated profile deep-dives.
3. **Diagnostic feedback loop:** optionally inspect a sample of `seen.jsonl` to report false positives / false negatives and propose concrete edits to `thresholds`, `veto_*` instructions, or `skip_authors`.

---

## 7. Safety & Hygiene Rules

- **Secrets:** Never commit `.env`, `config.yaml`, `cookies.txt`, or `data/` artifacts. Never echo `GEMINI_API_KEY` or `TG_BOT_TOKEN` in responses.
- **Engagement mode:** Default to `--no-engage` (passive observation) unless the user explicitly asks to actively train their feed with likes/bookmarks.
- **No captcha bypass:** Respect all platform stop-cocks; pause and hand over to the human if any verification screen appears.
- **Code edits:** Keep changes modular inside `src/ai_doomscroller/` and verify with `python -m py_compile` and `ai-doomscroller --help` after edits.
