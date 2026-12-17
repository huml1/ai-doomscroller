"""Fast uiautomator2 controller for Threads (com.instagram.barcelona) over Android ADB.

Handles Jetpack Compose UI hierarchies (where headers can appear out of order in raw XML)
by sorting `FeedPostRow` segments strictly by vertical screen coordinates.
"""

from __future__ import annotations

import hashlib
import random
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from .adb_controller import (
    AndroidADBController,
    bezier_points,
    parse_bounds,
    parse_metric_int,
)

THREADS_PKG = "com.instagram.barcelona"

BLOCKER_PHRASES = (
    "confirm you're human",
    "confirm it's you",
    "we suspended your account",
    "suspicious activity",
    "try again later",
    "captcha",
    "подтвердите, что вы человек",
    "подтвердите, что это вы",
    "подозрительная активность",
    "аккаунт приостановлен",
    "доступ ограничен",
    "повторите попытку позже",
    "мы ограничили",
)

LOGIN_PHRASES = (
    "log in with instagram",
    "log in to threads",
    "войти с помощью instagram",
    "войти в threads",
)


def clean_threads_url(raw: str) -> Optional[str]:
    if not raw:
        return None
    m = re.search(r"https?://(?:www\.)?threads\.(?:com|net)/[^\s]+", raw)
    if not m:
        return None
    parts = urlsplit(m.group(0))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def check_vpn_active(root: ET.Element) -> bool:
    """Detect Android VPN status icon in systemui status bar."""
    for node in root.iter("node"):
        if (node.attrib.get("package") or "") != "com.android.systemui":
            continue
        desc = (node.attrib.get("content-desc") or "").lower()
        if "vpn" in desc:
            return True
    return False


def detect_screen_blocker(root: ET.Element, target_pkg: str) -> Optional[str]:
    """Detect captcha, account challenge, suspension, or forced login screen."""
    texts: list[str] = []
    for node in root.iter("node"):
        pkg = node.attrib.get("package") or ""
        if pkg != target_pkg:
            continue
        t = (node.attrib.get("text") or "").strip().lower()
        d = (node.attrib.get("content-desc") or "").strip().lower()
        if t:
            texts.append(t)
        if d:
            texts.append(d)
    joined = " | ".join(texts)
    for phrase in BLOCKER_PHRASES:
        if phrase in joined:
            return f"blocker_detected: {phrase}"
    for phrase in LOGIN_PHRASES:
        if phrase in joined:
            return f"login_required: {phrase}"
    return None


@dataclass
class ThreadPost:
    author: str = ""
    age: str = ""
    text: str = ""
    has_media: bool = False
    is_ad: bool = False
    likes: Optional[int] = None
    replies: Optional[int] = None
    reposts: Optional[int] = None
    shares: Optional[int] = None
    y_top: int = 0
    y_bottom: int = 0
    like_bounds: Optional[tuple[int, int, int, int]] = None
    share_bounds: Optional[tuple[int, int, int, int]] = None
    menu_bounds: Optional[tuple[int, int, int, int]] = None

    def fingerprint(self) -> str:
        norm_text = re.sub(r"\s+", " ", (self.text or "").strip().lower())
        raw = f"th|{self.author.lower()}|{norm_text[:120]}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def format_context(self) -> str:
        parts = ["Platform: Threads", f"Author: @{self.author or 'unknown'}"]
        if self.age:
            parts.append(f"Posted: {self.age}")
        metrics = []
        if self.likes is not None:
            metrics.append(f"likes={self.likes}")
        if self.replies is not None:
            metrics.append(f"replies={self.replies}")
        if self.reposts is not None:
            metrics.append(f"reposts={self.reposts}")
        if self.shares is not None:
            metrics.append(f"shares={self.shares}")
        if metrics:
            parts.append("Metrics: " + ", ".join(metrics))
        if self.has_media:
            parts.append("Attachment: photo/video media included")
        if self.text:
            parts.append(f"Post text:\n{self.text}")
        return "\n\n".join(parts)


@dataclass
class ThreadsScreenState:
    in_threads: bool = False
    is_main_feed: bool = False
    is_search_results: bool = False
    vpn_active: bool = False
    has_share_sheet: bool = False
    blocker: Optional[str] = None
    search_button_bounds: Optional[tuple[int, int, int, int]] = None
    main_feed_tab_bounds: Optional[tuple[int, int, int, int]] = None
    search_input_bounds: Optional[tuple[int, int, int, int]] = None
    posts: list[ThreadPost] = field(default_factory=list)


class ThreadsController:
    """High-level Threads feed reader & interaction helper built on AndroidADBController."""

    def __init__(self, ctrl: AndroidADBController) -> None:
        self.ctrl = ctrl

    @property
    def d(self):
        return self.ctrl.d

    def open_threads(self) -> None:
        self.d.app_start(THREADS_PKG)
        time.sleep(3.2)

    def parse_screen(self, root: Optional[ET.Element] = None) -> ThreadsScreenState:
        if root is None:
            root = self.ctrl.dump_xml()

        state = ThreadsScreenState()
        state.vpn_active = check_vpn_active(root)
        state.blocker = detect_screen_blocker(root, THREADS_PKG)

        rows: list[tuple[int, int, str, dict]] = []

        for node in root.iter("node"):
            pkg = node.attrib.get("package") or ""
            if pkg == THREADS_PKG:
                state.in_threads = True
            rid = (node.attrib.get("resource-id") or "").replace(f"{THREADS_PKG}:id/", "")
            text = (node.attrib.get("text") or "").strip()
            desc = (node.attrib.get("content-desc") or "").strip()

            if rid == "MainFeedScreen":
                state.is_main_feed = True
            elif rid == "main_feed_search_button":
                state.search_button_bounds = parse_bounds(node.attrib.get("bounds", ""))
            elif rid == "barcelona_tab_main_feed":
                state.main_feed_tab_bounds = parse_bounds(node.attrib.get("bounds", ""))
            elif rid == "BdsSearchBarInput":
                state.search_input_bounds = parse_bounds(node.attrib.get("bounds", ""))
                if text and text.lower() not in ("поиск", "search"):
                    state.is_search_results = True
            elif rid in ("serp_navigation_bar_menu_button", "sort_filter_picker"):
                state.is_search_results = True

            low_t, low_d = text.lower(), desc.lower()
            share_labels = ("copy link", "link", "ссылка", "копировать ссылку")
            if low_t in share_labels or low_d in share_labels:
                state.has_share_sheet = True

            if rid == "FeedPostRow":
                b = parse_bounds(node.attrib.get("bounds", ""))
                if not b:
                    continue
                kind, info = self._classify_feed_row(node, b)
                if kind:
                    rows.append((b[1], b[3], kind, info))

        # Jetpack Compose emits headers after bodies in XML order -> sort strictly by vertical y1
        rows.sort(key=lambda item: (item[0], item[1]))

        posts: list[ThreadPost] = []
        current: Optional[ThreadPost] = None

        for y1, y2, kind, info in rows:
            if kind == "header":
                if current is not None:
                    posts.append(current)
                current = ThreadPost(
                    author=info.get("author", ""),
                    age=info.get("age", ""),
                    is_ad=bool(info.get("is_ad", False)),
                    y_top=y1,
                    y_bottom=y2,
                    menu_bounds=info.get("menu_bounds"),
                )
            elif current is not None:
                if kind == "text":
                    txt = info.get("text", "")
                    if txt:
                        current.text = (current.text + "\n" + txt).strip() if current.text else txt
                    if info.get("is_ad"):
                        current.is_ad = True
                    current.y_bottom = max(current.y_bottom, y2)
                elif kind == "media":
                    current.has_media = True
                    current.y_bottom = max(current.y_bottom, y2)
                elif kind == "ufi":
                    current.likes = info.get("likes")
                    current.replies = info.get("replies")
                    current.reposts = info.get("reposts")
                    current.shares = info.get("shares")
                    current.like_bounds = info.get("like_bounds")
                    current.share_bounds = info.get("share_bounds")
                    current.y_bottom = max(current.y_bottom, y2)

        if current is not None:
            posts.append(current)

        valid_posts: list[ThreadPost] = []
        for p in posts:
            if not p.author:
                continue
            if len((p.text or "").strip()) >= 10 or p.has_media:
                valid_posts.append(p)

        state.posts = valid_posts
        return state

    def _classify_feed_row(
        self, row_node: ET.Element, row_bounds: tuple[int, int, int, int]
    ) -> tuple[str, dict]:
        has_header = False
        has_text = False
        has_ufi = False
        has_media = False
        is_ad = False

        author = ""
        age = ""
        menu_bounds = None
        text_chunks: list[str] = []
        likes = replies = reposts = shares = None
        like_bounds = share_bounds = None

        for child in row_node.iter("node"):
            rid = (child.attrib.get("resource-id") or "").replace(f"{THREADS_PKG}:id/", "")
            t = (child.attrib.get("text") or "").strip()
            d = (child.attrib.get("content-desc") or "").strip()
            b = parse_bounds(child.attrib.get("bounds", ""))
            low_t, low_d = t.lower(), d.lower()

            if low_t in ("реклама", "sponsored") or low_d in ("реклама", "sponsored"):
                is_ad = True

            if rid == "feed_post_header":
                has_header = True
                for hchild in child.iter("node"):
                    hd = (hchild.attrib.get("content-desc") or "").strip()
                    ht = (hchild.attrib.get("text") or "").strip()
                    cand = hd or ht
                    if not cand:
                        continue
                    m_pub = re.match(r"^([^\s]+)\s+(?:posted|replied|сделал|ответил)", cand, re.IGNORECASE)
                    if m_pub and not author:
                        author = m_pub.group(1).strip()
                    elif hchild.attrib.get("class") == "android.widget.Button":
                        is_age_token = bool(
                            re.search(r"^\d+\s*(?:мин|ч|дн|нед|мес|г|m|h|d|w|y)\.?$", cand, re.IGNORECASE)
                        )
                        if not author and not is_age_token:
                            author = cand.strip()
                        elif not age and is_age_token:
                            age = cand.strip()
            elif rid == "feed_post_action_menu_button" and b:
                menu_bounds = b
            elif rid == "feed_post_text":
                has_text = True
                for tchild in child.iter("node"):
                    tt = (tchild.attrib.get("text") or "").strip()
                    if tt and tt not in text_chunks:
                        text_chunks.append(tt)
            elif rid == "feed_post_ufi_like_button":
                has_ufi = True
                likes = parse_metric_int(d or t)
                like_bounds = b
            elif rid == "feed_post_ufi_reply_button":
                has_ufi = True
                replies = parse_metric_int(d or t)
            elif rid == "feed_post_ufi_repost_button":
                has_ufi = True
                reposts = parse_metric_int(d or t)
            elif rid == "feed_post_ufi_share_button":
                has_ufi = True
                shares = parse_metric_int(d or t)
                share_bounds = b
            elif rid == "IgLazyRow" or any(
                kw in low_d for kw in ("photo preview", "video preview", "предпросмотр фото", "предпросмотр видео")
            ):
                has_media = True

        if has_header:
            return "header", {"author": author, "age": age, "is_ad": is_ad, "menu_bounds": menu_bounds}
        if has_ufi:
            return "ufi", {
                "likes": likes,
                "replies": replies,
                "reposts": reposts,
                "shares": shares,
                "like_bounds": like_bounds,
                "share_bounds": share_bounds,
            }
        if has_text:
            return "text", {"text": "\n".join(text_chunks).strip(), "is_ad": is_ad}
        if has_media:
            return "media", {}
        return "", {}

    def recover_to_feed(self, state: ThreadsScreenState, allow_search: bool = False) -> str:
        if not state.in_threads:
            self.open_threads()
            return "opened Threads"
        if state.has_share_sheet:
            self.ctrl.press_back()
            time.sleep(0.75)
            return "dismissed share sheet"
        if allow_search:
            if state.is_search_results:
                return "no action"
            self.ctrl.press_back()
            time.sleep(0.9)
            return "pressed Back toward search results"
        if not state.is_main_feed:
            if state.main_feed_tab_bounds:
                self.ctrl.human_tap(state.main_feed_tab_bounds)
                time.sleep(1.1)
                return "tapped MainFeed tab"
            self.ctrl.press_back()
            time.sleep(0.9)
            return "pressed Back toward MainFeedScreen"
        return "no action"

    def open_main_feed(self) -> bool:
        """Ensure Threads is open on the main algorithmic For You / Following feed."""
        self.open_threads()
        for _ in range(5):
            state = self.parse_screen()
            if not state.in_threads:
                self.open_threads()
                continue
            if state.has_share_sheet:
                self.ctrl.press_back()
                time.sleep(0.75)
                continue
            if state.is_main_feed:
                return True
            if state.main_feed_tab_bounds:
                self.ctrl.human_tap(state.main_feed_tab_bounds)
                time.sleep(1.2)
                continue
            self.ctrl.press_back()
            time.sleep(0.9)
        return self.parse_screen().is_main_feed

    def search_query(self, query: str) -> bool:
        """Open Threads search bar, enter query (any Unicode text), and wait for SERP posts."""
        query = (query or "").strip()
        if not query:
            return False

        reached = False
        for _ in range(5):
            state = self.parse_screen()
            if not state.in_threads:
                self.open_threads()
                continue
            if state.has_share_sheet:
                self.ctrl.press_back()
                time.sleep(0.75)
                continue
            if state.search_input_bounds:
                reached = True
                break
            if state.search_button_bounds:
                self.ctrl.human_tap(state.search_button_bounds)
                time.sleep(1.4)
                continue
            if state.main_feed_tab_bounds:
                self.ctrl.human_tap(state.main_feed_tab_bounds)
                time.sleep(1.2)
                continue
            self.ctrl.press_back()
            time.sleep(0.9)

        if not reached:
            print(f"  [TH SEARCH WARN] Could not locate Threads search input for query={query!r}")
            return False

        ed = self.d(className="android.widget.EditText")
        if not ed.exists(timeout=3.0):
            return False
        ed.click()
        time.sleep(0.7)
        ed2 = self.d(className="android.widget.EditText")
        if not ed2.exists(timeout=2.5):
            return False
        ed2.set_text(query)
        time.sleep(0.7)
        self.d.press("enter")

        deadline = time.time() + 8.0
        while time.time() < deadline:
            time.sleep(1.1)
            try:
                st = self.parse_screen()
            except Exception:
                continue
            if st.is_search_results and st.posts:
                return True

        st = self.parse_screen()
        return bool(st.is_search_results)

    def copy_post_link(self, post: ThreadPost, last_url: Optional[str] = None) -> Optional[str]:
        """Tap Share -> 'Copy link'/'Link'/'Ссылка' -> read URL -> ensure share sheet is closed."""
        if not post.share_bounds:
            return None
        x1, y1, x2, y2 = post.share_bounds
        if y1 < 130 or y2 > self.ctrl.height - 60:
            return None

        self.ctrl.clear_clipboard()
        self.ctrl.human_tap(post.share_bounds)
        time.sleep(random.uniform(1.0, 1.4))

        copy_bounds: Optional[tuple[int, int, int, int]] = None
        share_labels = ("copy link", "link", "ссылка", "копировать ссылку")
        try:
            root = self.ctrl.dump_xml()
            for node in root.iter("node"):
                t = (node.attrib.get("text") or "").strip().lower()
                d = (node.attrib.get("content-desc") or "").strip().lower()
                b = parse_bounds(node.attrib.get("bounds", ""))
                if b and (t in share_labels or d in share_labels):
                    copy_bounds = b
                    break
        except Exception:
            return None

        if not copy_bounds:
            self.ctrl.press_back()
            time.sleep(0.7)
            return None

        cx = (copy_bounds[0] + copy_bounds[2]) // 2
        cy = max(100, copy_bounds[1] - 18)
        self.d.click(cx + random.randint(-6, 6), cy + random.randint(-4, 4))

        url: Optional[str] = None
        for _ in range(4):
            time.sleep(0.45)
            raw_clip = self.ctrl.read_clipboard()
            cand = clean_threads_url(raw_clip)
            if cand and (not last_url or cand != last_url):
                url = cand
                break

        try:
            check_state = self.parse_screen()
            if check_state.has_share_sheet:
                self.ctrl.press_back()
                time.sleep(0.75)
        except Exception:
            pass

        return url

    def like_post(self, post: ThreadPost) -> bool:
        if not post.like_bounds:
            return False
        _, y1, _, y2 = post.like_bounds
        if y1 < 130 or y2 > self.ctrl.height - 60:
            return False
        self.ctrl.human_tap(post.like_bounds)
        return True

    def scroll_feed(self) -> dict[str, int]:
        """Smooth organic scroll (~55-70% of viewport) so short text posts are not skipped."""
        w, h = self.ctrl.width, self.ctrl.height
        x1 = random.randint(int(w * 0.45), int(w * 0.78))
        y1 = random.randint(int(h * 0.72), int(h * 0.80))
        x2 = max(120, min(w - 100, x1 + random.randint(-90, 60)))
        y2 = random.randint(int(h * 0.16), int(h * 0.25))

        steps = random.randint(10, 14)
        step_sec = random.uniform(0.018, 0.028)
        cx = (x1 + x2) / 2 + random.randint(-55, 45)
        cy = (y1 + y2) / 2 + random.randint(-30, 30)
        pts = bezier_points((x1, y1), (cx, cy), (x2, y2), steps=steps)
        self.d.swipe_points(pts, step_sec)
        return {
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": int(round(steps * step_sec * 1000)),
        }
