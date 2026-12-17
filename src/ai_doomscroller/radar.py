"""AI Doomscroller — Autonomous AI Research Radar & Feed Curator for Threads + Instagram Reels.

Capabilities:
- Device-agnostic Android ADB + uiautomator2 control (real phone or any emulator).
- 3-Stage multimodal Reels funnel:
    Stage 1: 1 frame + caption preview -> fast swipe (~1.5-2s) on off-topic/veto items.
    Stage 2: 2nd frame + full caption + top comments -> second-pass evaluation.
    Stage 3: Silent live playback audio capture via scrcpy + local faster-whisper -> final verdict.
- Hybrid Feed + Search Query rotation (`--mode hybrid`) to continuously steer & diversify feeds.
- Pre-API AuthorFilter (`skip_authors` + per-session save caps) to avoid creator echo chambers.
- Cross-session SHA-1 deduplication, hourly engagement budgets, and captcha/login stop-cock.
- Structured Markdown + JSONL output with live heartbeat `status.json`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml

from .adb_controller import AndroidADBController
from .audio_transcriber import ReelAudioTranscriber
from .decision_client import DecisionResult, DryRunEvaluator, create_evaluator
from .threads_controller import (
    ThreadPost,
    ThreadsController,
    check_vpn_active,
    detect_screen_blocker,
)

INSTAGRAM_PKG = "com.instagram.android"

QUOTA_ERROR_MARKERS = (
    "429",
    "RESOURCE_EXHAUSTED",
    "quota",
    "API_KEY_INVALID",
    "PERMISSION_DENIED",
    "INVALID_ARGUMENT",
)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, val = s.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and val and not os.environ.get(key):
            os.environ[key] = val


def rand_range(pair: list[float]) -> float:
    return random.uniform(float(pair[0]), float(pair[1]))


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def rel_path_str(target: Path, base: Path) -> str:
    try:
        return str(target.relative_to(base)).replace("\\", "/")
    except ValueError:
        return str(target).replace("\\", "/")


class SeenKeyStore:
    """Persistent cross-session deduplication store for Threads & Reels."""

    def __init__(self, path: Path, persist: bool = True) -> None:
        self.path = path
        self.persist = persist
        self.keys: set[str] = set()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                k = line.strip()
                if k:
                    self.keys.add(k)

    def has(self, key: str) -> bool:
        return key in self.keys

    def add(self, key: str) -> None:
        if not key or key in self.keys:
            return
        self.keys.add(key)
        if not self.persist:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(key + "\n")


class HourlyBudget:
    def __init__(self, max_per_hour: int) -> None:
        self.max_per_hour = max_per_hour
        self.timestamps: list[float] = []

    def can_spend(self) -> bool:
        now = time.time()
        self.timestamps = [t for t in self.timestamps if now - t < 3600]
        return len(self.timestamps) < self.max_per_hour

    def spend(self) -> None:
        self.timestamps.append(time.time())


def normalize_author(author: Optional[str]) -> str:
    return str(author or "").strip().lstrip("@").lower()


class AuthorFilter:
    """Prevents single-creator echo chambers via explicit skip_authors + per-session save caps."""

    def __init__(
        self,
        prompts_data: dict[str, Any],
        cli_skip_authors: str = "",
        cli_max_reels: int = -1,
        cli_max_threads: int = -1,
    ) -> None:
        af = prompts_data.get("author_filter")
        if not isinstance(af, dict):
            af = {}

        self.skip_global: set[str] = set()
        self.skip_by_platform: dict[str, set[str]] = {"reels": set(), "threads": set()}

        def _ingest_skip(raw: Any) -> None:
            if isinstance(raw, list):
                for x in raw:
                    n = normalize_author(x)
                    if n:
                        self.skip_global.add(n)
            elif isinstance(raw, dict):
                for x in raw.get("all") or []:
                    n = normalize_author(x)
                    if n:
                        self.skip_global.add(n)
                for plat in ("reels", "threads"):
                    for x in raw.get(plat) or []:
                        n = normalize_author(x)
                        if n:
                            self.skip_by_platform[plat].add(n)

        _ingest_skip(prompts_data.get("skip_authors"))
        _ingest_skip(af.get("skip_authors"))
        if cli_skip_authors and cli_skip_authors.strip():
            for token in cli_skip_authors.split(","):
                n = normalize_author(token)
                if n:
                    self.skip_global.add(n)

        caps_raw = af.get("max_saved_per_session")
        if not isinstance(caps_raw, dict):
            caps_raw = {}
        default_reels_cap = int(caps_raw.get("reels", 3))
        default_threads_cap = int(caps_raw.get("threads", 4))
        self.max_saved: dict[str, int] = {
            "reels": cli_max_reels if cli_max_reels >= 0 else default_reels_cap,
            "threads": cli_max_threads if cli_max_threads >= 0 else default_threads_cap,
        }

        self.saved_counts: dict[str, dict[str, int]] = {"reels": {}, "threads": {}}
        self.skipped_counts: dict[str, dict[str, int]] = {"reels": {}, "threads": {}}
        self.capped_authors: dict[str, list[str]] = {"reels": [], "threads": []}

    def check_skip(self, platform: str, author: Optional[str]) -> Optional[str]:
        a = normalize_author(author)
        if not a:
            return None
        if a in self.skip_global or a in self.skip_by_platform.get(platform, set()):
            self.skipped_counts[platform][a] = self.skipped_counts[platform].get(a, 0) + 1
            return "skip_authors"
        cap = self.max_saved.get(platform, 0)
        cur = self.saved_counts[platform].get(a, 0)
        if cap > 0 and cur >= cap:
            self.skipped_counts[platform][a] = self.skipped_counts[platform].get(a, 0) + 1
            return f"cap {cur}/{cap}"
        return None

    def record_saved(self, platform: str, author: Optional[str]) -> tuple[int, int, bool]:
        a = normalize_author(author)
        if not a:
            return 0, self.max_saved.get(platform, 0), False
        cnt = self.saved_counts[platform].get(a, 0) + 1
        self.saved_counts[platform][a] = cnt
        cap = self.max_saved.get(platform, 0)
        just_capped = cap > 0 and cnt == cap
        if just_capped and a not in self.capped_authors[platform]:
            self.capped_authors[platform].append(a)
        return cnt, cap, just_capped

    def all_skip_list(self) -> list[str]:
        merged = set(self.skip_global) | self.skip_by_platform["reels"] | self.skip_by_platform["threads"]
        return sorted(merged)

    def summary_dict(self) -> dict[str, Any]:
        return {
            "skip_authors": self.all_skip_list(),
            "max_saved_per_session": dict(self.max_saved),
            "capped_authors": {
                "reels": list(self.capped_authors["reels"]),
                "threads": list(self.capped_authors["threads"]),
            },
            "skipped_by_author": {
                "reels": dict(sorted(self.skipped_counts["reels"].items(), key=lambda kv: -kv[1])),
                "threads": dict(sorted(self.skipped_counts["threads"].items(), key=lambda kv: -kv[1])),
            },
        }


def reel_dedup_key(author: str, caption_preview: str) -> str:
    if not author and not caption_preview:
        return ""
    raw = f"ig|{(author or '').lower()}|{(caption_preview or '').strip().lower()[:80]}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def append_finding_md(md_path: Path, record: dict[str, Any]) -> None:
    md_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not md_path.exists()
    with md_path.open("a", encoding="utf-8") as f:
        if is_new:
            f.write(f"# AI Doomscroller Findings ({record.get('session_id', '')})\n\n")
        plat = "Threads" if record["platform"] == "threads" else "Reels"
        badge = "TOP" if record["action"] == "top" else "SAVE"
        url = record.get("url") or "(link not copied)"
        f.write(f"## [{badge}] {plat} | @{record.get('author') or 'unknown'} — score `{record['score']:.2f}`\n")
        f.write(f"- **URL:** {url}\n")
        src = record.get("source") or "feed"
        if src.startswith("search:"):
            f.write(f"- **Source:** Search `{src.split(':', 1)[1]}`\n")
        else:
            f.write("- **Source:** Main Feed\n")
        f.write(f"- **Timestamp:** {record['timestamp']}\n")
        if record.get("post_date"):
            f.write(f"- **Posted:** {record['post_date']}\n")
        metrics_str = record.get("metrics_str", "")
        if metrics_str:
            f.write(f"- **Metrics:** {metrics_str}\n")
        text_body = (record.get("text") or "").strip()
        if text_body:
            quoted = text_body.replace("\n", "\n  > ")
            f.write(f"- **Caption / Text:**\n  > {quoted}\n")
        tr_body = (record.get("transcript") or "").strip()
        if tr_body:
            tr_lang = record.get("transcript_lang") or "?"
            tr_quoted = tr_body.replace("\n", "\n  > ")
            f.write(f"- **Audio Transcript (`{tr_lang}`):**\n  > {tr_quoted}\n")
        if record.get("top_comments"):
            f.write("- **Top Comments:**\n")
            for c in record["top_comments"]:
                f.write(f"  - {c}\n")
        if record.get("screenshots"):
            f.write("- **Screenshots:** " + ", ".join(f"`{p}`" for p in record["screenshots"]) + "\n")
        f.write(f"- **Verdict:** `{record.get('reason', '')}`\n\n---\n\n")


def is_quota_or_auth_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(m.lower() in msg.lower() for m in QUOTA_ERROR_MARKERS)


def write_status(
    data_dir: Path,
    session_dir: Path,
    status: dict[str, Any],
    findings_md: Path,
    findings_jsonl: Path,
) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    status["last_heartbeat"] = datetime.now().isoformat(timespec="seconds")
    payload = json.dumps(status, ensure_ascii=False, indent=2)
    (session_dir / "status.json").write_text(payload, encoding="utf-8")
    (data_dir / "radar_latest_status.json").write_text(payload, encoding="utf-8")
    if findings_md.exists():
        shutil.copyfile(findings_md, data_dir / "radar_latest_findings.md")
    if findings_jsonl.exists():
        shutil.copyfile(findings_jsonl, data_dir / "radar_latest_findings.jsonl")


def send_telegram_summary(status: dict[str, Any]) -> None:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[TG] TG_BOT_TOKEN or TG_CHAT_ID not set in environment — skipping Telegram notification.")
        return
    try:
        import httpx

        lines = [
            f"AI Doomscroller [{status['session_id']}]",
            f"Status: {status['status']} ({status['elapsed_min']:.1f} min)",
            f"Threads: {status['threads_seen']} seen | {status['threads_saved']} saved ({status['threads_top']} TOP)",
            f"Reels: {status['reels_seen']} seen | {status['reels_saved']} saved ({status['reels_top']} TOP)",
            (
                f"Audio (Whisper): {status.get('reels_transcribed', 0)} transcribed "
                f"(+{status.get('reels_audio_upgraded', 0)} upgraded / -{status.get('reels_audio_dropped', 0)} dropped)"
            ),
            f"Tokens: {status['tokens_used']}",
        ]
        if status.get("stop_reason"):
            lines.append(f"Stop reason: {status['stop_reason']}")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        httpx.post(url, json={"chat_id": chat_id, "text": "\n".join(lines)}, timeout=10.0)
        print("[TG] Session summary sent.")
    except Exception as exc:
        print(f"[TG] Failed to notify: {exc}")


def run_threads_phase(
    ctrl: AndroidADBController,
    th: ThreadsController,
    evaluator: Any,
    seen_store: SeenKeyStore,
    like_budget: HourlyBudget,
    cfg: dict[str, Any],
    args: argparse.Namespace,
    data_dir: Path,
    session_dir: Path,
    status: dict[str, Any],
    findings_jsonl: Path,
    findings_md: Path,
    seen_log: Path,
    duration_min: float = 0.0,
    search_query: Optional[str] = None,
    author_filter: Optional[AuthorFilter] = None,
) -> Optional[str]:
    """Run Threads feed or search scanning phase. Returns stop_reason string if halted early, else None."""
    sess_cfg = cfg["session"]
    timing_cfg = cfg["human_timing"]
    phase_min = duration_min if duration_min > 0 else float(args.threads_min)
    deadline = time.time() + phase_min * 60.0
    max_posts = args.threads_limit if args.threads_limit > 0 else 9999
    shots_dir = session_dir / "screenshots"
    source_label = f"search:{search_query}" if search_query else "feed"
    mode_tag = f"SEARCH '{search_query}'" if search_query else "FEED"

    print(
        f"\n================ THREADS [{mode_tag}] ({phase_min:.1f} min, "
        f"round {status.get('current_round', 1)}/{status.get('total_rounds', 1)}) ================"
    )
    status["current_phase"] = f"threads:{source_label}"
    write_status(data_dir, session_dir, status, findings_md, findings_jsonl)

    if search_query:
        if not th.search_query(search_query):
            print(f"  [TH SEARCH] Failed to open results for {search_query!r} -> skipping slot.")
            return None
        status.setdefault("queries_used", []).append(f"threads:{search_query}")
    else:
        th.open_main_feed()

    vpn_miss_streak = 0
    empty_scroll_streak = 0
    recover_streak = 0
    api_err_streak = 0
    last_copied_url: Optional[str] = None
    pending_no_ufi: dict[str, int] = {}
    author_skipped_fps: set[str] = set()
    processed = 0

    while time.time() < deadline and processed < max_posts:
        try:
            root = ctrl.dump_xml()
            state = th.parse_screen(root)
        except Exception as exc:
            print(f"  [THREADS WARN] dump failed: {exc}")
            time.sleep(1.5)
            continue

        if args.check_android_vpn:
            if not state.vpn_active:
                vpn_miss_streak += 1
                print(f"  [VPN WARN] VPN icon not detected in Android status bar ({vpn_miss_streak}/2)")
                if vpn_miss_streak >= 2:
                    return "vpn_disconnected"
                time.sleep(2.5)
                continue
            vpn_miss_streak = 0

        if state.blocker:
            print(f"  [STOP-COCK] {state.blocker}")
            return state.blocker

        on_target_screen = state.is_search_results if search_query else state.is_main_feed
        if not state.in_threads or state.has_share_sheet or not on_target_screen:
            recover_streak += 1
            if search_query and recover_streak >= 3:
                print(f"  [THREADS RECOVER] Re-running search {search_query!r} after {recover_streak} misses...")
                if not th.search_query(search_query):
                    print(f"  [THREADS WATCHDOG] Could not return to search {search_query!r} -> ending slot.")
                    break
                recover_streak = 0
                continue
            action = th.recover_to_feed(state, allow_search=bool(search_query))
            print(
                f"  [THREADS RECOVER] in_th={state.in_threads} feed={state.is_main_feed} "
                f"serp={state.is_search_results} share={state.has_share_sheet} -> {action}"
            )
            time.sleep(1.0)
            continue
        recover_streak = 0

        new_posts: list[ThreadPost] = []
        deferred_any = False
        for p in state.posts:
            fp = p.fingerprint()
            if seen_store.has(fp) or fp in author_skipped_fps:
                continue
            if p.share_bounds is None and p.y_bottom >= ctrl.height - 240 and pending_no_ufi.get(fp, 0) < 1:
                pending_no_ufi[fp] = pending_no_ufi.get(fp, 0) + 1
                deferred_any = True
                continue
            new_posts.append(p)

        if not new_posts:
            if not deferred_any:
                empty_scroll_streak += 1
            if empty_scroll_streak >= 8:
                print("  [THREADS WATCHDOG] 8 scrolls with no new posts -> ending Threads phase early.")
                break
            th.scroll_feed()
            time.sleep(random.uniform(1.4, 2.4))
            continue
        empty_scroll_streak = 0

        cached_screen_jpeg: Optional[bytes] = None

        for p in new_posts:
            if time.time() >= deadline or processed >= max_posts:
                break
            fp = p.fingerprint()
            pending_no_ufi.pop(fp, None)

            if author_filter is not None:
                af_reason = author_filter.check_skip("threads", p.author)
                if af_reason:
                    author_skipped_fps.add(fp)
                    status["threads_author_skipped"] = status.get("threads_author_skipped", 0) + 1
                    status["author_filter"] = author_filter.summary_dict()
                    print(f"  [TH AUTHOR SKIP] @{p.author} ({af_reason}) -> skip (0 API)")
                    continue

            seen_store.add(fp)

            if p.is_ad and sess_cfg.get("skip_ads", True):
                print(f"  [TH AD] @{p.author} -> skip")
                continue

            processed += 1
            status["threads_seen"] += 1
            left_m = max(0.0, (deadline - time.time()) / 60.0)
            preview = (p.text or "").replace("\n", " ")[:90]
            print(f"\n--- Thread #{processed} (left {left_m:.1f}m) | @{p.author} ({p.age}) | likes={p.likes} replies={p.replies} ---")
            print(f"  text: {preview!r}" + (" [+media]" if p.has_media else ""))

            imgs: list[bytes] = []
            shot_rels: list[str] = []
            attach_img = args.threads_media == "always" or (args.threads_media == "auto" and p.has_media)
            if attach_img:
                if cached_screen_jpeg is None:
                    cached_screen_jpeg = ctrl.screencap_bytes(
                        max_width=int(sess_cfg.get("jpeg_max_width", 540)),
                        jpeg_quality=int(sess_cfg.get("jpeg_quality", 78)),
                    )
                imgs.append(cached_screen_jpeg)

            try:
                decision: DecisionResult = evaluator.evaluate_text(p.format_context(), imgs)
                api_err_streak = 0
            except Exception as exc:
                print(f"  [API ERROR] Thread post error: {exc}")
                if is_quota_or_auth_error(exc):
                    return f"api_quota_or_auth_error: {str(exc)[:180]}"
                api_err_streak += 1
                if api_err_streak >= 4:
                    return f"api_repeated_errors ({api_err_streak}x): {str(exc)[:180]}"
                time.sleep(8.0)
                continue

            status["tokens_used"] += decision.tokens_used
            print(
                f"  [DECISION] action={decision.action.upper()} score={decision.score:.2f} "
                f"({decision.reason}) tok={decision.tokens_used}"
            )

            url: Optional[str] = None
            engaged: list[str] = []

            if decision.action in ("save", "top"):
                if cached_screen_jpeg is None:
                    cached_screen_jpeg = ctrl.screencap_bytes(
                        max_width=int(sess_cfg.get("jpeg_max_width", 540)),
                        jpeg_quality=int(sess_cfg.get("jpeg_quality", 78)),
                    )
                shots_dir.mkdir(parents=True, exist_ok=True)
                shot_file = shots_dir / f"th_{datetime.now().strftime('%H%M%S')}_{processed:03d}.jpg"
                shot_file.write_bytes(cached_screen_jpeg)
                shot_rels.append(rel_path_str(shot_file, data_dir))

                allow_engage = (not args.dry_run) and (not args.no_engage)
                if allow_engage:
                    like_p = 0.80 if decision.action == "top" else 0.35
                    if random.random() < like_p and like_budget.can_spend():
                        if th.like_post(p):
                            like_budget.spend()
                            engaged.append("like")
                            time.sleep(rand_range(timing_cfg["after_action_pause_sec"]))

                url = th.copy_post_link(p, last_url=last_copied_url)
                if url:
                    last_copied_url = url
                print(f"  [LINK] {url or 'not copied (off-screen or missing)'}")

            record = {
                "session_id": status["session_id"],
                "platform": "threads",
                "source": source_label,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "author": p.author,
                "post_date": p.age,
                "text": p.text,
                "has_media": p.has_media,
                "likes": p.likes,
                "replies": p.replies,
                "reposts": p.reposts,
                "shares": p.shares,
                "metrics_str": f"likes={p.likes} | replies={p.replies} | reposts={p.reposts} | shares={p.shares}",
                "action": decision.action,
                "score": decision.score,
                "reason": decision.reason,
                "answers": decision.answers,
                "tokens_used": decision.tokens_used,
                "engaged": engaged,
                "url": url,
                "screenshots": shot_rels,
            }
            append_jsonl(seen_log, record)
            if decision.action in ("save", "top"):
                status["threads_saved"] += 1
                if decision.action == "top":
                    status["threads_top"] += 1
                if author_filter is not None:
                    cnt, cap, just_capped = author_filter.record_saved("threads", p.author)
                    status["author_filter"] = author_filter.summary_dict()
                    if just_capped:
                        print(f"  [AUTHOR CAP] @{p.author} reached {cnt}/{cap} saved in Threads -> skipping further posts this session")
                append_jsonl(findings_jsonl, record)
                append_finding_md(findings_md, record)

            write_status(data_dir, session_dir, status, findings_md, findings_jsonl)
            time.sleep(random.uniform(0.6, 1.6))

        if time.time() < deadline and processed < max_posts:
            sw = th.scroll_feed()
            print(f"  [TH SCROLL] ({sw['x1']},{sw['y1']}) -> ({sw['x2']},{sw['y2']}) in {sw['duration_ms']}ms")
            time.sleep(random.uniform(1.2, 2.2))

    return None


def run_reels_phase(
    ctrl: AndroidADBController,
    evaluator: Any,
    seen_store: SeenKeyStore,
    like_budget: HourlyBudget,
    bookmark_budget: HourlyBudget,
    cfg: dict[str, Any],
    args: argparse.Namespace,
    data_dir: Path,
    session_dir: Path,
    status: dict[str, Any],
    findings_jsonl: Path,
    findings_md: Path,
    seen_log: Path,
    duration_min: float = 0.0,
    search_query: Optional[str] = None,
    transcriber: Optional[ReelAudioTranscriber] = None,
    audio_budget: Optional[HourlyBudget] = None,
    author_filter: Optional[AuthorFilter] = None,
) -> Optional[str]:
    """Run Instagram Reels 3-stage funnel scanning phase. Returns stop_reason if halted early."""
    sess_cfg = cfg["session"]
    timing_cfg = cfg["human_timing"]
    wd_cfg = cfg["network_watchdog"]
    audio_cfg = cfg.get("audio_whisper") or {}
    min_score_for_audio = float(audio_cfg.get("min_score_for_audio", 0.38))
    always_transcribe_save_top = bool(audio_cfg.get("always_transcribe_save_top", True))
    short_caption_max_chars = int(audio_cfg.get("short_caption_max_chars", 350))
    phase_min = duration_min if duration_min > 0 else float(args.reels_min)
    deadline = time.time() + phase_min * 60.0
    max_reels = args.reels_limit if args.reels_limit > 0 else 9999
    shots_dir = session_dir / "screenshots"
    source_label = f"search:{search_query}" if search_query else "feed"
    mode_tag = f"SEARCH '{search_query}'" if search_query else "FEED"

    print(
        f"\n================ INSTAGRAM REELS [{mode_tag}] ({phase_min:.1f} min, "
        f"round {status.get('current_round', 1)}/{status.get('total_rounds', 1)}) ================"
    )
    status["current_phase"] = f"reels:{source_label}"
    write_status(data_dir, session_dir, status, findings_md, findings_jsonl)

    if search_query:
        if not ctrl.search_and_open_reels(search_query):
            print(f"  [IG SEARCH] Failed to open Reels results for {search_query!r} -> skipping slot.")
            return None
        status.setdefault("queries_used", []).append(f"reels:{search_query}")
    else:
        ctrl.open_reels_feed()
    time.sleep(1.2)

    vpn_miss_streak = 0
    api_err_streak = 0
    last_copied_url: Optional[str] = None
    last_fp = ""
    stuck_cycles = 0
    processed = 0

    while time.time() < deadline and processed < max_reels:
        time.sleep(rand_range(timing_cfg["initial_wait_sec"]))
        try:
            root = ctrl.dump_xml()
            snap = ctrl.parse_reel_screen(root)
        except Exception as exc:
            print(f"  [REELS WARN] UI dump failed: {exc}")
            time.sleep(1.5)
            stuck_cycles += 1
            if stuck_cycles >= int(wd_cfg["max_stuck_cycles"]):
                time.sleep(int(wd_cfg["cooldown_sec"]))
                stuck_cycles = 0
            continue

        if args.check_android_vpn:
            if not check_vpn_active(root):
                vpn_miss_streak += 1
                print(f"  [VPN WARN] VPN icon not detected in Android status bar ({vpn_miss_streak}/2)")
                if vpn_miss_streak >= 2:
                    return "vpn_disconnected"
                time.sleep(2.5)
                continue
            vpn_miss_streak = 0

        blocker = detect_screen_blocker(root, INSTAGRAM_PKG)
        if blocker:
            print(f"  [STOP-COCK] {blocker}")
            return blocker

        if not snap.in_instagram or not snap.is_reels_screen or snap.has_overlay:
            if search_query and snap.in_instagram and not snap.has_overlay and snap.is_search_results:
                reentered = ctrl.open_first_search_reel_card(root, pick_random_top=True)
                print(f"  [REELS SEARCH RECOVER] Re-entering Reels from search grid -> ok={reentered}")
                if not reentered:
                    break
                time.sleep(0.9)
                continue
            recovery = ctrl.recover_to_reels(snap)
            print(
                f"  [REELS RECOVER] in_ig={snap.in_instagram} reels={snap.is_reels_screen} "
                f"overlay={snap.has_overlay} -> {recovery}"
            )
            time.sleep(0.9)
            continue

        fp = snap.fingerprint()
        if fp == last_fp or (not snap.author and not snap.caption_preview):
            stuck_cycles += 1
            print(f"  [REELS WATCHDOG] Same/empty screen ({stuck_cycles}/{wd_cfg['max_stuck_cycles']})")
            if stuck_cycles >= int(wd_cfg["max_stuck_cycles"]):
                time.sleep(int(wd_cfg["cooldown_sec"]))
                stuck_cycles = 0
            ctrl.human_swipe_next()
            continue
        stuck_cycles = 0
        last_fp = fp

        if snap.is_ad and sess_cfg.get("skip_ads", True):
            print(f"  [IG AD] @{snap.author} -> skip")
            ctrl.human_swipe_next()
            continue

        if author_filter is not None:
            af_reason = author_filter.check_skip("reels", snap.author)
            if af_reason:
                status["reels_author_skipped"] = status.get("reels_author_skipped", 0) + 1
                status["author_filter"] = author_filter.summary_dict()
                print(f"  [IG AUTHOR SKIP] @{snap.author} ({af_reason}) -> instant swipe (0 API / 0 Whisper)")
                write_status(data_dir, session_dir, status, findings_md, findings_jsonl)
                ctrl.human_swipe_next()
                continue

        dkey = reel_dedup_key(snap.author, snap.caption_preview)
        if dkey and seen_store.has(dkey):
            print(f"  [IG DUP] @{snap.author} already seen -> skip")
            ctrl.human_swipe_next()
            continue
        if dkey:
            seen_store.add(dkey)

        processed += 1
        status["reels_seen"] += 1
        reel_started_ts = time.time()
        left_m = max(0.0, (deadline - time.time()) / 60.0)
        print(f"\n--- Reel #{processed} (left {left_m:.1f}m) ---")

        # Stage 1 (Fast Triage): 1 instant frame, no comment expansion -> off-topic swipes in ~1.5-2s
        ts_tag = datetime.now().strftime("%H%M%S")
        n_shots = int(sess_cfg.get("screenshots_per_reel", 2))
        shots_bytes: list[bytes] = []
        shots_files: list[Path] = []
        shots_rels: list[str] = []

        shot1_file = shots_dir / f"ig_{ts_tag}_{processed:03d}_f1.jpg"
        img1 = ctrl.screencap_bytes(
            max_width=int(sess_cfg.get("jpeg_max_width", 540)),
            jpeg_quality=int(sess_cfg.get("jpeg_quality", 78)),
            save_path=shot1_file,
        )
        shots_bytes.append(img1)
        shots_files.append(shot1_file)
        shots_rels.append(rel_path_str(shot1_file, data_dir))

        print(
            f"  @{snap.author or '?'} | likes={snap.likes} saves={snap.saves} comments={snap.comments_count} "
            f"| caption: {(snap.caption_full or snap.caption_preview).replace(chr(10), ' ')[:85]!r}"
        )

        try:
            decision: DecisionResult = evaluator.evaluate(snap, shots_bytes)
            api_err_streak = 0
        except Exception as exc:
            print(f"  [API ERROR] Reel error: {exc}")
            if is_quota_or_auth_error(exc):
                return f"api_quota_or_auth_error: {str(exc)[:180]}"
            api_err_streak += 1
            if api_err_streak >= 4:
                return f"api_repeated_errors ({api_err_streak}x): {str(exc)[:180]}"
            time.sleep(10.0)
            ctrl.human_swipe_next()
            continue

        status["tokens_used"] += decision.tokens_used
        dwell_now = time.time() - reel_started_ts
        print(
            f"  [STAGE-1] action={decision.action.upper()} score={decision.score:.2f} "
            f"({decision.reason}) tok={decision.tokens_used} [{dwell_now:.1f}s]"
        )

        url: Optional[str] = None
        engaged: list[str] = []
        transcript = ""
        transcript_lang = ""
        transcript_dur = 0.0

        if decision.action == "skip":
            extra_skip = rand_range(timing_cfg["skip_watch_sec"])
            if extra_skip > 0.02:
                time.sleep(extra_skip)
        else:
            # Stage 2: capture 2nd frame + expand full caption & top comments -> re-evaluate
            if n_shots >= 2:
                time.sleep(rand_range(sess_cfg["screenshot_gap_sec"]))
                shot2_file = shots_dir / f"ig_{ts_tag}_{processed:03d}_f2.jpg"
                img2 = ctrl.screencap_bytes(
                    max_width=int(sess_cfg.get("jpeg_max_width", 540)),
                    jpeg_quality=int(sess_cfg.get("jpeg_quality", 78)),
                    save_path=shot2_file,
                )
                shots_bytes.append(img2)
                shots_files.append(shot2_file)
                shots_rels.append(rel_path_str(shot2_file, data_dir))

            should_expand = (
                snap.caption_bounds
                and (decision.action in ("save", "top") or sess_cfg.get("expand_caption_on_watch", True))
                and random.random() <= float(sess_cfg.get("expand_caption_prob", 1.0))
            )
            if should_expand:
                snap = ctrl.expand_and_read_caption(snap)

            if (not args.dry_run) and (len(shots_bytes) > 1 or snap.caption_full or snap.top_comments):
                try:
                    decision2: DecisionResult = evaluator.evaluate(snap, shots_bytes)
                    status["tokens_used"] += decision2.tokens_used
                    print(
                        f"  [STAGE-2] action={decision2.action.upper()} score={decision2.score:.2f} "
                        f"({decision2.reason}) tok={decision2.tokens_used}"
                    )
                    decision = decision2
                except Exception as exc:
                    print(f"  [STAGE-2 WARN] Re-check failed, keeping Stage-1 decision: {exc}")

            # Stage 3: silent playback audio capture + local faster-whisper re-evaluation
            if decision.action != "skip" and transcriber is not None and not args.dry_run:
                cap_len = len((snap.caption_full or snap.caption_preview or "").strip())
                wants_audio = (
                    (decision.action in ("save", "top") and (always_transcribe_save_top or cap_len < short_caption_max_chars))
                    or (decision.action == "watch" and decision.score >= min_score_for_audio and cap_len < short_caption_max_chars)
                )
                if wants_audio:
                    use_scrcpy = getattr(transcriber, "source", "scrcpy") == "scrcpy"
                    if (not use_scrcpy) and transcriber.is_in_cooldown():
                        print(f"  [STAGE-3 SKIP] Whisper audio in cooldown ({int(transcriber.cooldown_remaining_sec())}s left)")
                    elif audio_budget is not None and not audio_budget.can_spend():
                        print("  [STAGE-3 SKIP] Hourly audio budget reached")
                    else:
                        tr = None
                        if use_scrcpy:
                            if audio_budget is not None:
                                audio_budget.spend()
                            rec_s = int(round(getattr(transcriber, "scrcpy_record_sec", 15.0)))
                            print(f"  [STAGE-3 AUDIO] Capturing live playback audio via scrcpy ({rec_s}s, silent)...")
                            tr = transcriber.transcribe_scrcpy()
                        else:
                            url = ctrl.copy_reel_link(snap, last_url=last_copied_url)
                            if url:
                                last_copied_url = url
                                if audio_budget is not None:
                                    audio_budget.spend()
                                print(f"  [STAGE-3 AUDIO] Downloading via yt-dlp + Whisper ({url})...")
                                tr = transcriber.transcribe_url(url)
                            else:
                                print("  [STAGE-3 WARN] Could not copy link for audio check, keeping Stage-2 decision.")

                        if tr is not None and tr.ok and tr.text:
                            transcript = tr.text
                            transcript_lang = tr.language
                            transcript_dur = tr.duration_sec
                            status["reels_transcribed"] = int(status.get("reels_transcribed", 0)) + 1
                            prev_action = decision.action
                            prev_score = decision.score
                            src_lbl = "rec" if use_scrcpy else "dl"
                            print(
                                f"  [WHISPER] lang={tr.language} dur={tr.duration_sec}s "
                                f"{src_lbl}={tr.download_sec}s tr={tr.transcribe_sec}s chars={len(tr.text)} "
                                f"| {tr.text[:110]!r}"
                            )
                            try:
                                decision3: DecisionResult = evaluator.evaluate(snap, shots_bytes, transcript=transcript)
                                status["tokens_used"] += decision3.tokens_used
                                print(
                                    f"  [STAGE-3 DECISION] action={decision3.action.upper()} "
                                    f"score={decision3.score:.2f} (was {prev_action.upper()} {prev_score:.2f}) "
                                    f"({decision3.reason}) tok={decision3.tokens_used}"
                                )
                                decision = decision3
                                if prev_action == "watch" and decision.action in ("save", "top"):
                                    status["reels_audio_upgraded"] = int(status.get("reels_audio_upgraded", 0)) + 1
                                    print("  [STAGE-3 UPGRADE] Borderline WATCH promoted to SAVE/TOP by audio transcript.")
                                elif prev_action in ("save", "top") and decision.action in ("skip", "watch"):
                                    status["reels_audio_dropped"] = int(status.get("reels_audio_dropped", 0)) + 1
                                    print("  [STAGE-3 DROP] Downgraded after hearing audio (fluff or hidden bait).")
                            except Exception as exc:
                                print(f"  [STAGE-3 WARN] Audio re-eval failed, keeping Stage-2 decision: {exc}")
                        elif tr is not None:
                            print(f"  [STAGE-3 WARN] Transcript unavailable ({tr.error}), keeping Stage-2 decision.")

            if decision.action == "skip":
                print("  [DROP] Final decision SKIP -> swiping immediately.")
            elif decision.action == "watch":
                watch_t = rand_range(timing_cfg["watch_only_sec"])
                rem = max(0.0, watch_t - (time.time() - reel_started_ts))
                print(f"  [WATCH] Target {watch_t:.1f}s (sleeping {rem:.1f}s more to train algorithm)...")
                if rem > 0:
                    time.sleep(rem)
            else:
                target_w = rand_range(timing_cfg["save_watch_sec"]) if not args.dry_run else 1.0
                rem = max(0.0, target_w - (time.time() - reel_started_ts))
                print(f"  [SAVE] Target {target_w:.1f}s (sleeping {rem:.1f}s more + engaging)...")
                if rem > 0:
                    time.sleep(rem)

                allow_engage = (not args.dry_run) and (not args.no_engage)
                if allow_engage:
                    like_p = float(timing_cfg["like_prob_on_top" if decision.action == "top" else "like_prob_on_save"])
                    bm_p = float(timing_cfg["bookmark_prob_on_top" if decision.action == "top" else "bookmark_prob_on_save"])
                    if snap.like_bounds and random.random() < like_p and like_budget.can_spend():
                        ctrl.human_tap(snap.like_bounds)
                        like_budget.spend()
                        engaged.append("like")
                        time.sleep(rand_range(timing_cfg["after_action_pause_sec"]))
                    if snap.save_bounds and random.random() < bm_p and bookmark_budget.can_spend():
                        ctrl.human_tap(snap.save_bounds)
                        bookmark_budget.spend()
                        engaged.append("bookmark")
                        time.sleep(rand_range(timing_cfg["after_action_pause_sec"]))

                if not url:
                    url = ctrl.copy_reel_link(snap, last_url=last_copied_url)
                    if url:
                        last_copied_url = url
                print(f"  [LINK] {url or 'FAILED TO COPY'}")

        record = {
            "session_id": status["session_id"],
            "platform": "reels",
            "source": source_label,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "author": snap.author,
            "author_bio": snap.author_bio,
            "post_date": snap.post_date,
            "text": snap.caption_full or snap.caption_preview,
            "transcript": transcript,
            "transcript_lang": transcript_lang,
            "transcript_duration_sec": transcript_dur,
            "top_comments": snap.top_comments,
            "likes": snap.likes,
            "comments_count": snap.comments_count,
            "shares": snap.shares,
            "saves": snap.saves,
            "metrics_str": f"likes={snap.likes} | comments={snap.comments_count} | shares={snap.shares} | saves={snap.saves}",
            "action": decision.action,
            "score": decision.score,
            "reason": decision.reason,
            "answers": decision.answers,
            "tokens_used": decision.tokens_used,
            "engaged": engaged,
            "url": url,
            "screenshots": shots_rels if decision.action in ("save", "top") else [],
        }
        append_jsonl(seen_log, record)
        if decision.action in ("save", "top"):
            status["reels_saved"] += 1
            if decision.action == "top":
                status["reels_top"] += 1
            if author_filter is not None:
                cnt, cap, just_capped = author_filter.record_saved("reels", snap.author)
                status["author_filter"] = author_filter.summary_dict()
                if just_capped:
                    print(
                        f"  [AUTHOR CAP] @{snap.author} reached {cnt}/{cap} saved in Reels -> "
                        "skipping further reels this session (added to deep-dive shortlist)"
                    )
            append_jsonl(findings_jsonl, record)
            append_finding_md(findings_md, record)
        else:
            for fpath in shots_files:
                fpath.unlink(missing_ok=True)

        write_status(data_dir, session_dir, status, findings_md, findings_jsonl)

        if time.time() < deadline and processed < max_reels:
            sw = ctrl.human_swipe_next()
            print(f"  [IG SWIPE] ({sw['x1']},{sw['y1']}) -> ({sw['x2']},{sw['y2']}) in {sw['duration_ms']}ms")

    return None


def extract_queries(prompts_data: dict[str, Any], platform: str, cli_queries: str) -> list[str]:
    """Return ordered list of search queries for platform ('reels' or 'threads')."""
    if cli_queries and cli_queries.strip():
        return [q.strip() for q in cli_queries.split(",") if q.strip()]
    sq = prompts_data.get("search_queries")
    if isinstance(sq, dict):
        items = sq.get(platform) or sq.get("all") or []
    elif isinstance(sq, list):
        items = sq
    else:
        items = []
    return [str(q).strip() for q in items if str(q).strip()]


def build_platform_slots(
    total_min: float,
    mode: str,
    queries: list[str],
    q_cursor: int,
    search_ratio: float,
    queries_per_phase: int,
) -> tuple[list[tuple[Optional[str], float]], int]:
    """Build ordered (search_query_or_None, duration_min) slots for one platform round."""
    if total_min <= 0:
        return [], q_cursor

    effective_mode = mode
    if effective_mode == "auto":
        effective_mode = "hybrid" if queries else "feed"
    if effective_mode in ("hybrid", "search") and not queries:
        effective_mode = "feed"

    if effective_mode == "feed":
        return [(None, total_min)], q_cursor

    n_q = max(1, int(queries_per_phase))
    if total_min < 6.0:
        n_q = 1
    n_q = min(n_q, len(queries))

    picked: list[str] = []
    for _ in range(n_q):
        picked.append(queries[q_cursor % len(queries)])
        q_cursor += 1

    if effective_mode == "search":
        per_q = total_min / len(picked)
        return [(q, per_q) for q in picked], q_cursor

    ratio = min(0.85, max(0.20, float(search_ratio)))
    feed_min = round(total_min * (1.0 - ratio), 2)
    search_total = max(0.2, total_min - feed_min)
    per_q = round(search_total / len(picked), 2)
    slots: list[tuple[Optional[str], float]] = [(None, max(0.2, feed_min))]
    for q in picked:
        slots.append((q, max(0.2, per_q)))
    return slots, q_cursor


def resolve_config_path(raw: str) -> Path:
    p = Path(raw)
    if p.exists():
        return p
    if raw == "config.yaml":
        fallback = Path("config.example.yaml")
        if fallback.exists():
            print("[CONFIG] config.yaml not found -> using config.example.yaml")
            return fallback
    raise FileNotFoundError(
        f"Config file not found: {p}. Copy config.example.yaml to config.yaml or pass --config <path>."
    )


def run_radar(args: argparse.Namespace) -> None:
    cwd = Path.cwd()
    load_dotenv(cwd / ".env")

    config_path = resolve_config_path(args.config)
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    adb_cfg = cfg["adb"]
    dec_cfg = dict(cfg["decision"])
    if args.backend:
        dec_cfg["backend"] = args.backend
    if args.model:
        dec_cfg["model"] = args.model

    prompts_raw = args.prompts or cfg.get("session", {}).get("prompts_file", "examples/prompts/content_research.yaml")
    prompts_path = Path(prompts_raw)
    if not prompts_path.exists():
        raise FileNotFoundError(f"Prompts file not found: {prompts_path}")

    prompts_data = yaml.safe_load(prompts_path.read_text(encoding="utf-8")) or {}
    if "questions" in prompts_data:
        dec_cfg["questions"] = prompts_data["questions"]
    if "thresholds" in prompts_data:
        dec_cfg["thresholds"] = prompts_data["thresholds"]
    if "weights" in prompts_data:
        dec_cfg["weights"] = prompts_data["weights"]

    th_queries = extract_queries(prompts_data, "threads", args.queries)
    ig_queries = extract_queries(prompts_data, "reels", args.queries)
    author_filter = AuthorFilter(
        prompts_data=prompts_data,
        cli_skip_authors=args.skip_authors,
        cli_max_reels=args.max_per_author_reels,
        cli_max_threads=args.max_per_author_threads,
    )
    print(
        f"[PROMPTS] Loaded {len(dec_cfg.get('questions', {}))} questions from {prompts_path.name} "
        f"| search_queries: threads={len(th_queries)}, reels={len(ig_queries)} | mode={args.mode}"
    )
    print(
        f"[AUTHORS] skip_authors={author_filter.all_skip_list() or '[]'} "
        f"| session_caps: reels={author_filter.max_saved['reels']}, threads={author_filter.max_saved['threads']}"
    )

    data_dir = Path(args.data_dir).resolve()
    sessions_dir = data_dir / "radar_sessions"
    seen_keys_file = data_dir / "radar_seen_keys.txt"
    latest_status_file = data_dir / "radar_latest_status.json"
    latest_findings_md = data_dir / "radar_latest_findings.md"

    session_id = args.session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    session_dir = sessions_dir / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    findings_jsonl = session_dir / "findings.jsonl"
    findings_md = session_dir / "findings.md"
    seen_log = session_dir / "seen.jsonl"

    empty_placeholder = "_(No saved findings yet)_"
    start_ts = time.time()
    total_rounds = max(1, int(args.rounds))
    status: dict[str, Any] = {
        "session_id": session_id,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "finished_at": None,
        "last_heartbeat": datetime.now().isoformat(timespec="seconds"),
        "status": "running",
        "stop_reason": None,
        "current_round": 1,
        "total_rounds": total_rounds,
        "current_phase": "init",
        "mode": args.mode,
        "queries_used": [],
        "prompts_file": prompts_path.name,
        "dry_run": bool(args.dry_run),
        "engage_enabled": bool(not args.no_engage and not args.dry_run),
        "threads_seen": 0,
        "threads_saved": 0,
        "threads_top": 0,
        "threads_author_skipped": 0,
        "reels_seen": 0,
        "reels_saved": 0,
        "reels_top": 0,
        "reels_author_skipped": 0,
        "reels_transcribed": 0,
        "reels_audio_upgraded": 0,
        "reels_audio_dropped": 0,
        "author_filter": author_filter.summary_dict(),
        "tokens_used": 0,
        "elapsed_min": 0.0,
        "findings_jsonl": str(findings_jsonl),
        "findings_md": str(findings_md),
    }
    if not findings_md.exists():
        findings_md.write_text(f"# AI Doomscroller Findings ({session_id})\n\n{empty_placeholder}\n", encoding="utf-8")
    write_status(data_dir, session_dir, status, findings_md, findings_jsonl)

    adb_exe = args.adb_exe or adb_cfg.get("executable", "adb")
    device = args.device or adb_cfg.get("device", "")
    ctrl = AndroidADBController(adb_exe, device)
    ctrl.connect()
    print(f"[ADB] Connected to {ctrl.device} ({ctrl.width}x{ctrl.height})")
    th = ThreadsController(ctrl)

    if args.dry_run:
        evaluator: Any = DryRunEvaluator(simulate_save_first=args.test_copy_link)
        print("[MODE] DRY-RUN (zero LLM API calls)")
    else:
        evaluator = create_evaluator(dec_cfg)
        eng_str = "PASSIVE (no likes/bookmarks)" if args.no_engage else "ENGAGE (likes/bookmarks enabled)"
        print(f"[MODE] LIVE ({evaluator.__class__.__name__}: {evaluator.model}) | {eng_str} | rounds={total_rounds}")

    seen_store = SeenKeyStore(seen_keys_file, persist=not args.dry_run)
    th_like_budget = HourlyBudget(12)
    ig_like_budget = HourlyBudget(int(cfg["human_timing"].get("max_likes_per_hour", 18)))
    ig_bm_budget = HourlyBudget(int(cfg["human_timing"].get("max_bookmarks_per_hour", 20)))

    audio_cfg = dict(cfg.get("audio_whisper") or {})
    audio_cfg.setdefault("adb_exe", ctrl.adb_exe)
    audio_cfg["adb_device"] = ctrl.device
    ig_audio_budget = HourlyBudget(int(audio_cfg.get("max_audio_per_hour", 120)))
    transcriber: Optional[ReelAudioTranscriber] = None
    audio_enabled = bool(audio_cfg.get("enabled", True)) and (not args.no_audio) and (not args.dry_run) and (args.reels_min > 0)
    if audio_enabled:
        try:
            transcriber = ReelAudioTranscriber(audio_cfg)
            transcriber.preload()
            print(
                f"[AUDIO] Stage-3 source={transcriber.source} "
                f"(record={transcriber.scrcpy_record_sec:.0f}s, device={ctrl.device})"
            )
        except Exception as exc:
            print(f"[WHISPER WARN] Failed to initialize local Whisper ({exc}) -> continuing without audio.")
            transcriber = None
    elif args.no_audio:
        print("[WHISPER] Disabled via --no-audio flag.")

    th_q_cursor = 0
    ig_q_cursor = 0
    stop_reason: Optional[str] = None
    try:
        for rnd in range(1, total_rounds + 1):
            status["current_round"] = rnd
            status["elapsed_min"] = round((time.time() - start_ts) / 60.0, 2)
            write_status(data_dir, session_dir, status, findings_md, findings_jsonl)

            if args.threads_min > 0:
                th_slots, th_q_cursor = build_platform_slots(
                    total_min=args.threads_min,
                    mode=args.mode,
                    queries=th_queries,
                    q_cursor=th_q_cursor,
                    search_ratio=args.search_ratio,
                    queries_per_phase=args.queries_per_phase,
                )
                for idx, (sq, slot_min) in enumerate(th_slots):
                    if findings_md.exists() and empty_placeholder in findings_md.read_text(encoding="utf-8"):
                        findings_md.unlink()
                    stop_reason = run_threads_phase(
                        ctrl=ctrl,
                        th=th,
                        evaluator=evaluator,
                        seen_store=seen_store,
                        like_budget=th_like_budget,
                        cfg=cfg,
                        args=args,
                        data_dir=data_dir,
                        session_dir=session_dir,
                        status=status,
                        findings_jsonl=findings_jsonl,
                        findings_md=findings_md,
                        seen_log=seen_log,
                        duration_min=slot_min,
                        search_query=sq,
                        author_filter=author_filter,
                    )
                    if stop_reason:
                        break
                    if idx < len(th_slots) - 1:
                        time.sleep(random.uniform(2.5, 4.5))
                if stop_reason:
                    break

            if args.threads_min > 0 and args.reels_min > 0 and args.pause_sec > 0:
                status["current_phase"] = "pause"
                status["elapsed_min"] = round((time.time() - start_ts) / 60.0, 2)
                write_status(data_dir, session_dir, status, findings_md, findings_jsonl)
                p_sec = random.uniform(args.pause_sec * 0.8, args.pause_sec * 1.2)
                print(f"\n[PAUSE] Switching Threads -> Reels in {p_sec:.1f}s...")
                time.sleep(p_sec)

            if args.reels_min > 0:
                ig_slots, ig_q_cursor = build_platform_slots(
                    total_min=args.reels_min,
                    mode=args.mode,
                    queries=ig_queries,
                    q_cursor=ig_q_cursor,
                    search_ratio=args.search_ratio,
                    queries_per_phase=args.queries_per_phase,
                )
                for idx, (sq, slot_min) in enumerate(ig_slots):
                    if findings_md.exists() and empty_placeholder in findings_md.read_text(encoding="utf-8"):
                        findings_md.unlink()
                    stop_reason = run_reels_phase(
                        ctrl=ctrl,
                        evaluator=evaluator,
                        seen_store=seen_store,
                        like_budget=ig_like_budget,
                        bookmark_budget=ig_bm_budget,
                        cfg=cfg,
                        args=args,
                        data_dir=data_dir,
                        session_dir=session_dir,
                        status=status,
                        findings_jsonl=findings_jsonl,
                        findings_md=findings_md,
                        seen_log=seen_log,
                        duration_min=slot_min,
                        search_query=sq,
                        transcriber=transcriber,
                        audio_budget=ig_audio_budget,
                        author_filter=author_filter,
                    )
                    if stop_reason:
                        break
                    if idx < len(ig_slots) - 1:
                        time.sleep(random.uniform(2.5, 4.5))
                if stop_reason:
                    break

            if rnd < total_rounds and args.round_pause_sec > 0:
                status["current_phase"] = "round_pause"
                status["elapsed_min"] = round((time.time() - start_ts) / 60.0, 2)
                write_status(data_dir, session_dir, status, findings_md, findings_jsonl)
                rp_sec = random.uniform(args.round_pause_sec * 0.8, args.round_pause_sec * 1.2)
                print(f"\n[ROUND PAUSE] Round {rnd}/{total_rounds} done. Sleeping {rp_sec:.1f}s before next round...")
                time.sleep(rp_sec)

        if stop_reason:
            if stop_reason == "vpn_disconnected":
                status["status"] = "stopped_vpn_off"
            elif stop_reason.startswith("api_quota"):
                status["status"] = "stopped_quota"
            elif stop_reason.startswith("api_repeated"):
                status["status"] = "stopped_api_error"
            else:
                status["status"] = "stopped_blocker"
            status["stop_reason"] = stop_reason
        else:
            status["status"] = "completed"
    except KeyboardInterrupt:
        status["status"] = "interrupted"
        status["stop_reason"] = "KeyboardInterrupt"
        print("\n[STOPPED] Interrupted by user.")
    except Exception as exc:
        status["status"] = "stopped_error"
        status["stop_reason"] = str(exc)
        print(f"\n[FATAL ERROR] {exc}")
        raise
    finally:
        try:
            ctrl.pause_playback(go_home=True)
            print("[CLEANUP] Playback paused (returned to Android home screen).")
        except Exception as exc:
            print(f"[CLEANUP WARN] Could not pause playback: {exc}")
        status["finished_at"] = datetime.now().isoformat(timespec="seconds")
        status["elapsed_min"] = round((time.time() - start_ts) / 60.0, 2)
        status["author_filter"] = author_filter.summary_dict()
        if not findings_md.exists():
            findings_md.write_text(
                f"# AI Doomscroller Findings ({session_id})\n\n_(No items scored above the save threshold in this session.)_\n",
                encoding="utf-8",
            )
        af_sum = status["author_filter"]
        capped_ig = af_sum["capped_authors"]["reels"]
        capped_th = af_sum["capped_authors"]["threads"]
        if capped_ig or capped_th:
            with findings_md.open("a", encoding="utf-8") as f:
                f.write("\n## Authors Reaching Session Cap (Candidates for Profile Deep-Dive)\n\n")
                if capped_ig:
                    f.write("- **Reels:** " + ", ".join(f"`@{a}`" for a in capped_ig) + "\n")
                if capped_th:
                    f.write("- **Threads:** " + ", ".join(f"`@{a}`" for a in capped_th) + "\n")
                f.write("\n")
        write_status(data_dir, session_dir, status, findings_md, findings_jsonl)
        print("\n==================== RADAR SESSION SUMMARY ====================")
        print(f"  Session  : {session_id} | Status: {status['status']}")
        print(
            f"  Threads  : {status['threads_seen']} seen / {status['threads_saved']} saved "
            f"({status['threads_top']} TOP) | author-skipped: {status.get('threads_author_skipped', 0)}"
        )
        print(
            f"  Reels    : {status['reels_seen']} seen / {status['reels_saved']} saved "
            f"({status['reels_top']} TOP) | author-skipped: {status.get('reels_author_skipped', 0)}"
        )
        print(
            f"  Audio    : {status.get('reels_transcribed', 0)} transcribed "
            f"(+{status.get('reels_audio_upgraded', 0)} upgraded / -{status.get('reels_audio_dropped', 0)} dropped)"
        )
        if capped_ig or capped_th:
            print(f"  Capped   : Reels={capped_ig or '[]'} | Threads={capped_th or '[]'}")
        print(f"  Elapsed  : {status['elapsed_min']:.1f} min | Tokens: {status['tokens_used']}")
        print(f"  Status   : {latest_status_file}")
        print(f"  Findings : {latest_findings_md}")
        if status.get("stop_reason"):
            print(f"  Reason   : {status['stop_reason']}")
        print("===============================================================")
        if args.notify_tg:
            send_telegram_summary(status)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="ai-doomscroller",
        description="AI Doomscroller: Autonomous AI agent that doomscrolls Instagram Reels & Threads over Android ADB, transcribes speech locally (zero HTTP 429), and curates high-signal research.",
    )
    ap.add_argument("--config", default="config.yaml", help="Technical config YAML (falls back to config.example.yaml)")
    ap.add_argument("--prompts", default="", help="Rubric prompts YAML (default: session.prompts_file in config)")
    ap.add_argument("--data-dir", default="data", help="Directory for sessions, screenshots, JSONL & Markdown outputs")
    ap.add_argument("--adb-exe", default="", help="Override path to adb executable")
    ap.add_argument("--device", default="", help="Override ADB device serial or host:port (auto-detects single USB device if empty)")
    ap.add_argument("--backend", choices=["gemini-decision", "gemini-json"], default="", help="Override LLM evaluator backend")
    ap.add_argument("--model", default="", help="Override Gemini model name (e.g. gemini-decision-1 or gemini-2.5-flash)")
    ap.add_argument("--threads-min", type=float, default=12.0, help="Minutes to scan Threads per round (0 = skip Threads)")
    ap.add_argument("--reels-min", type=float, default=12.0, help="Minutes to scan Instagram Reels per round (0 = skip Reels)")
    ap.add_argument("--rounds", type=int, default=1, help="Number of Threads+Reels rounds")
    ap.add_argument("--round-pause-sec", type=float, default=50.0, help="Pause between consecutive rounds")
    ap.add_argument("--threads-limit", type=int, default=0, help="Optional max Threads posts per slot (0 = time-limited)")
    ap.add_argument("--reels-limit", type=int, default=0, help="Optional max Reels per slot (0 = time-limited)")
    ap.add_argument(
        "--mode",
        choices=["auto", "hybrid", "feed", "search"],
        default="auto",
        help="Scanning mode: auto (hybrid if search_queries exist), hybrid (feed+search), feed, or search",
    )
    ap.add_argument("--queries", default="", help="Comma-separated search queries override")
    ap.add_argument("--search-ratio", type=float, default=0.55, help="Fraction of phase time spent on search in hybrid mode")
    ap.add_argument("--queries-per-phase", type=int, default=2, help="How many search queries to rotate per platform per round")
    ap.add_argument("--pause-sec", type=float, default=35.0, help="Pause between Threads and Reels phases")
    ap.add_argument("--threads-media", choices=["auto", "never", "always"], default="auto", help="Attach screenshot to Threads posts")
    ap.add_argument("--no-engage", action="store_true", help="Passive observation mode: never tap Like or Bookmark")
    ap.add_argument("--no-audio", action="store_true", help="Disable Stage-3 local Whisper audio transcription for Reels")
    ap.add_argument("--skip-authors", default="", help="Comma-separated author handles to skip before API/Whisper")
    ap.add_argument("--max-per-author-reels", type=int, default=-1, help="Max saved Reels per author per session (-1=YAML/default 3, 0=unlimited)")
    ap.add_argument("--max-per-author-threads", type=int, default=-1, help="Max saved Threads per author per session (-1=YAML/default 4, 0=unlimited)")
    ap.add_argument("--check-android-vpn", action="store_true", help="Halt if Android status-bar VPN icon disappears")
    ap.add_argument("--dry-run", action="store_true", help="Verify UI navigation and selectors with zero LLM API calls")
    ap.add_argument("--test-copy-link", action="store_true", help="In dry-run, simulate saving the first item to test Copy Link")
    ap.add_argument("--session-id", default="", help="Custom session folder ID")
    ap.add_argument("--notify-tg", action="store_true", help="Send summary via Telegram (requires TG_BOT_TOKEN and TG_CHAT_ID)")
    return ap


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = build_arg_parser()
    args = ap.parse_args()
    run_radar(args)


if __name__ == "__main__":
    main()
