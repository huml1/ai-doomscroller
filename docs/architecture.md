# Architecture Deep Dive

## 1. Why Android ADB + `uiautomator2` Instead of Web Scrapers?

Traditional Instagram/Threads automation relies on browser automation (Playwright/Selenium) or unofficial private HTTP endpoints (`instagrapi`, `yt-dlp`). Those approaches fail in three ways for research & curation:

1. **Aggressive rate limits & login walls:** downloading Reel audio via `yt-dlp` without rotating authenticated cookies triggers `HTTP 429` within ~5–10 consecutive requests.
2. **No algorithmic feed training:** HTTP scraping reads static endpoints; it does not send authentic watch-time, fast-skip, comment-expansion, or selective bookmark signals back into the Reels recommendation engine.
3. **Standard `adb shell uiautomator dump` hangs on video playback:** Instagram Reels constantly renders video frames, causing stock Android `uiautomator dump` to block waiting for UI idle.

`ai-doomscroller` solves all three:
- Connects via **`uiautomator2`**'s on-device agent (`dump_hierarchy()` completes in **~0.09s** even during active 60 FPS video playback).
- Executes **quadratic Bezier right-thumb swipes** with three randomized velocity profiles (`normal`, `quick_flick`, `lazy_drag`) and randomized tap jitter inside element bounding boxes.
- Captures spoken audio straight from Android's audio pipeline via **`scrcpy --audio-source=playback`**, generating **zero extra HTTP requests** to Instagram.

---

## 2. The 3-Stage Multimodal Reels Funnel

Evaluating every Reel with multiple screenshots + full audio transcription would waste both time and API tokens on off-topic noise. Instead, Reels pass through a progressive funnel:

```text
Incoming Reel
  │
  ├─► [Pre-API Gate] Sponsored ad? Seen SHA-1 key? AuthorFilter skip/cap?
  │       └─ YES ─► Instant Bezier swipe (0 API tokens, 0 Whisper)
  │
  ├─► [Stage 1: Fast Visual Triage (~1.5–2.0s)]
  │       • 1 compressed JPEG frame (540px width) + caption preview + metrics
  │       • Evaluator returns: SKIP / WATCH / SAVE / TOP
  │       └─ SKIP or VETO ─► Immediate swipe (strong negative signal to IG algorithm)
  │
  ├─► [Stage 2: Context Expansion]
  │       • Captures frame #2 after ~1.4–2.2s (on-screen subtitles appear)
  │       • Taps left-safe zone of caption (avoiding #hashtags/@mentions) to read full text + top comments
  │       • Re-evaluates multimodal context
  │       └─ SKIP ─► Drop immediately
  │
  └─► [Stage 3: Silent Live Playback Audio + Local Whisper]
          • Triggered for SAVE/TOP and borderline WATCH items with short captions
          • Captures 15s of live Android playback audio via `scrcpy --audio-source=playback`
            (works even when host/emulator speakers are muted; zero HTTP 429!)
          • Decodes directly to 16 kHz mono float32 PCM via `ffmpeg` (bypasses PyAV conflicts)
          • Transcribes locally with `faster-whisper` + Silero VAD (CUDA GPU or CPU int8)
          • Re-evaluates with full spoken transcript:
              ├─ Promotes hidden spoken-word gems (WATCH → SAVE/TOP)
              └─ Drops spoken comment-bait / fluff (SAVE → SKIP/WATCH)
```

---

## 3. Threads Jetpack Compose Feed Reconstruction

Threads (`com.instagram.barcelona`) is rendered with Jetpack Compose, where XML hierarchy order does not match visual top-to-bottom order (post headers often appear *after* post bodies or action bars in raw XML).

`ThreadsController.parse_screen()` solves this by:
1. Classifying every `FeedPostRow` into `header`, `text`, `media`, or `ufi` (Like/Reply/Repost/Share bar).
2. Sorting all rows strictly by vertical screen bounds `(y1, y2)`.
3. Reassembling complete `ThreadPost` objects with metrics, media flags, and interactive button coordinates.
4. Deferring partially visible posts near the bottom edge until the next scroll brings their Share button on-screen, ensuring reliable link extraction.

---

## 4. Echo-Chamber Protection (`AuthorFilter`)

Algorithmic feeds quickly overfit to one prolific creator (sometimes serving 15–20 Reels from the same account in a single hour). `AuthorFilter` runs **before** screenshots, LLM API calls, and Whisper transcription:

- **`skip_authors`**: permanently bypasses specified handles (e.g., accounts you already audited separately).
- **`max_saved_per_session`**: defaults to `3` Reels / `4` Threads posts per author per session. Once capped, further posts from that creator are skipped at 0 cost, and the author is automatically listed under **"Authors Reaching Session Cap (Candidates for Profile Deep-Dive)"** at the bottom of `findings.md`.

In a real 3-hour hybrid production run, enabling `AuthorFilter` increased unique saved Reel authors from **12 → 55** while eliminating **40 redundant API + Whisper evaluations**.

---

## 5. Dual Multimodal Evaluation Backends

Both backends read the exact same YAML prompt schema (`examples/prompts/*.yaml`):

- **`gemini-decision` (`gemini-decision-1` via `client.decisions.create`)**: native calibrated probabilities (`noul` + `score`) designed specifically for fast binary/rubric triage with minimal token usage.
- **`gemini-json` (`gemini-2.5-flash` / `gemini-3-flash` via `client.models.generate_content`)**: universal structured JSON output fallback using `response_json_schema`, compatible with any standard Gemini API key.

---

## 6. Safety Guardrails

- **Hourly engagement budgets** (`max_likes_per_hour`, `max_bookmarks_per_hour`) + `--no-engage` passive mode.
- **Screen blocker stop-cock**: halts immediately on captcha, suspicious-activity warning, suspension notice, or forced login screen (EN + RU phrases).
- **Optional Android VPN status-bar watchdog** (`--check-android-vpn`).
- **Clean shutdown**: sends `KEYCODE_MEDIA_PAUSE` and returns to Android Home screen in `finally:`, even on `Ctrl+C`.
