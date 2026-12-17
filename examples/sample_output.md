# AI Doomscroller Findings (`demo_20261210`)

> Anonymized example of the Markdown report generated automatically at `data/radar_sessions/<session_id>/findings.md` (mirrored as structured JSONL in `findings.jsonl`).

## [TOP] Reels | @creator_lab_example — score `0.86`
- **URL:** https://www.instagram.com/reel/EXAMPLE_SHORTCODE_1/
- **Source:** Search `video retention breakdown`
- **Timestamp:** 2026-12-10T18:14:22
- **Posted:** 3d
- **Metrics:** likes=18400 | comments=142 | shares=2910 | saves=6420
- **Caption / Text:**
  > Why changing only the first 4 seconds took average view duration from 34% to 61% — side-by-side retention graph breakdown.
- **Audio Transcript (`en`):**
  > Most people open with a slow greeting and lose forty percent of viewers before second five. Instead, start right inside the contradiction, show the visual proof on screen within two seconds, and delay the explanation until the viewer is already asking why.
- **Top Comments:**
  - @editor_alex: Starting on the visual result instead of the setup fixed our intro drop-off immediately.
  - @studio_north: The save-to-like ratio on this breakdown says it all.
- **Screenshots:** `radar_sessions/demo_20261210/screenshots/ig_181410_004_f1.jpg`, `radar_sessions/demo_20261210/screenshots/ig_181412_004_f2.jpg`
- **Verdict:** `score=0.86 craft_depth=3.00/3 has_concrete_takeaway=0.94 veto=0.02`

---

## [SAVE] Threads | @indie_builder_example — score `0.68`
- **URL:** https://www.threads.com/@indie_builder_example/post/EXAMPLE_POST_2
- **Source:** Main Feed
- **Timestamp:** 2026-12-10T18:03:49
- **Posted:** 5h
- **Metrics:** likes=412 | replies=37 | reposts=28 | shares=19
- **Caption / Text:**
  > Stopped running A/B title tests with 3 tiny wording tweaks. Now we test 2 completely different psychological frames (curiosity gap vs concrete outcome) and kill the loser at 5,000 impressions. CTR jumped from 4.1% to 7.8% across the last 6 uploads.
- **Screenshots:** `radar_sessions/demo_20261210/screenshots/th_180348_011.jpg`
- **Verdict:** `score=0.68 craft_depth=2.00/3 has_concrete_takeaway=0.82 veto=0.04`

---

## Authors Reaching Session Cap (Candidates for Profile Deep-Dive)

- **Reels:** `@creator_lab_example`, `@editing_signals_example`
- **Threads:** `@indie_builder_example`

---

### Matching JSONL Schema (`findings.jsonl`)

Every saved entry is also appended as a single JSON line for downstream LLM pipelines or notebooks:

```json
{
  "session_id": "demo_20261210",
  "platform": "reels",
  "source": "search:video retention breakdown",
  "timestamp": "2026-12-10T18:14:22",
  "author": "creator_lab_example",
  "text": "Why changing only the first 4 seconds took average view duration from 34% to 61%...",
  "transcript": "Most people open with a slow greeting and lose forty percent of viewers...",
  "transcript_lang": "en",
  "transcript_duration_sec": 15.0,
  "likes": 18400,
  "comments_count": 142,
  "shares": 2910,
  "saves": 6420,
  "action": "top",
  "score": 0.86,
  "reason": "score=0.86 craft_depth=3.00/3 has_concrete_takeaway=0.94 veto=0.02",
  "engaged": ["like", "bookmark"],
  "url": "https://www.instagram.com/reel/EXAMPLE_SHORTCODE_1/",
  "screenshots": [
    "radar_sessions/demo_20261210/screenshots/ig_181410_004_f1.jpg",
    "radar_sessions/demo_20261210/screenshots/ig_181412_004_f2.jpg"
  ]
}
```
