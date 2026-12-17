"""Device-agnostic uiautomator2 controller for Instagram Reels over Android ADB.

Works with any Android device reachable via ADB:
- Real Android smartphones (USB or Wi-Fi ADB)
- Android Studio AVD
- MuMuPlayer, BlueStacks, LDPlayer, Genymotion, Waydroid

Key engineering details:
- Uses `uiautomator2.dump_hierarchy()` (~0.09s) instead of `adb shell uiautomator dump`,
  which hangs on active video playback.
- Uses quadratic Bezier thumb-arc swipes with randomized velocity profiles.
- Supports both English and Russian Instagram UI locales.
"""

from __future__ import annotations

import io
import os
import random
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from PIL import Image

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_bounds(bounds_str: str) -> Optional[tuple[int, int, int, int]]:
    m = BOUNDS_RE.match(bounds_str or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def parse_metric_int(raw: str) -> Optional[int]:
    """Extract integer from strings like '1.5K', '12.4M', '3 762', '12,4 тыс.'."""
    if not raw:
        return None
    s = raw.replace("\xa0", " ").strip()
    m = re.search(r"(\d[\d\s.,]*)\s*(тыс\.?|млн\.?|k|m)?", s, re.IGNORECASE)
    if not m:
        return None
    num_str = m.group(1).strip().replace(" ", "")
    suffix = (m.group(2) or "").lower().rstrip(".")
    if "," in num_str and "." not in num_str:
        if suffix or len(num_str.split(",")[-1]) <= 2:
            num_str = num_str.replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    try:
        val = float(num_str)
    except ValueError:
        return None
    if suffix in ("тыс", "k"):
        val *= 1_000
    elif suffix in ("млн", "m"):
        val *= 1_000_000
    return int(round(val))


def clean_instagram_url(raw: str) -> Optional[str]:
    if not raw:
        return None
    m = re.search(r"https?://(?:www\.)?instagram\.com/(?:reel|reels|p)/[A-Za-z0-9_-]+/?[^\s]*", raw)
    if not m:
        return None
    parts = urlsplit(m.group(0))
    path = parts.path if parts.path.endswith("/") else parts.path + "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def resolve_adb_executable(adb_exe: str = "") -> str:
    """Resolve explicit adb path or find `adb` on system PATH."""
    candidate = (adb_exe or "").strip()
    if candidate and candidate.lower() != "adb":
        return candidate
    found = shutil.which("adb")
    return found or "adb"


def detect_adb_devices(adb_exe: str) -> list[str]:
    """Return list of online ADB device serials from `adb devices`."""
    try:
        res = subprocess.run(
            [adb_exe, "devices"],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except Exception:
        return []
    devices: list[str] = []
    for line in (res.stdout or "").splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def get_host_clipboard() -> str:
    """Best-effort host OS clipboard read (helps when emulators auto-sync Android clipboard to host)."""
    if os.name == "nt":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            user32.GetClipboardData.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

            cf_unicodetext = 13
            if not user32.OpenClipboard(0):
                return ""
            try:
                handle = user32.GetClipboardData(cf_unicodetext)
                if not handle:
                    return ""
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr) or ""
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        except Exception:
            return ""
    if sys.platform == "darwin" and shutil.which("pbpaste"):
        try:
            res = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=3)
            return (res.stdout or "").strip()
        except Exception:
            return ""
    for cmd in (["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"]):
        if shutil.which(cmd[0]):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                if res.returncode == 0:
                    return (res.stdout or "").strip()
            except Exception:
                pass
    return ""


def clear_host_clipboard() -> None:
    """Clear host clipboard on Windows so emulator clipboard sync never returns stale URLs."""
    if os.name == "nt":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            if user32.OpenClipboard(0):
                try:
                    user32.EmptyClipboard()
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass


def bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    steps: int = 9,
) -> list[tuple[int, int]]:
    """Generate smooth quadratic Bezier curve points simulating a natural thumb arc."""
    pts: list[tuple[int, int]] = []
    for i in range(steps + 1):
        t = i / steps
        inv = 1.0 - t
        x = inv * inv * p0[0] + 2 * inv * t * p1[0] + t * t * p2[0]
        y = inv * inv * p0[1] + 2 * inv * t * p1[1] + t * t * p2[1]
        pts.append((int(round(x)), int(round(y))))
    return pts


@dataclass
class ReelSnapshot:
    author: str = ""
    author_bio: str = ""
    caption_preview: str = ""
    caption_full: str = ""
    post_date: str = ""
    top_comments: list[str] = field(default_factory=list)
    likes: Optional[int] = None
    comments_count: Optional[int] = None
    reposts: Optional[int] = None
    shares: Optional[int] = None
    saves: Optional[int] = None
    is_ad: bool = False
    in_instagram: bool = False
    is_reels_screen: bool = False
    is_search_reel: bool = False
    is_search_results: bool = False
    has_overlay: bool = False
    caption_bounds: Optional[tuple[int, int, int, int]] = None
    like_bounds: Optional[tuple[int, int, int, int]] = None
    save_bounds: Optional[tuple[int, int, int, int]] = None
    share_bounds: Optional[tuple[int, int, int, int]] = None
    video_bounds: Optional[tuple[int, int, int, int]] = None
    clips_tab_bounds: Optional[tuple[int, int, int, int]] = None
    search_tab_bounds: Optional[tuple[int, int, int, int]] = None
    search_edit_bounds: Optional[tuple[int, int, int, int]] = None
    top_left_back_bounds: Optional[tuple[int, int, int, int]] = None
    dimmer_bounds: Optional[tuple[int, int, int, int]] = None

    def fingerprint(self) -> str:
        return f"{self.author}|{self.caption_preview[:50]}|{self.likes}|{self.saves}"

    def save_to_like_ratio(self) -> Optional[float]:
        if self.likes and self.saves and self.likes > 0:
            return round(self.saves / self.likes, 2)
        return None


class AndroidADBController:
    """High-speed ADB + uiautomator2 controller for Instagram Reels on any Android device."""

    def __init__(self, adb_exe: str = "adb", device: str = "") -> None:
        self.adb_exe = resolve_adb_executable(adb_exe)
        self.device = (device or "").strip()
        self.width = 900
        self.height = 1600
        self.d = None

    def connect(self) -> None:
        if self.adb_exe and Path(self.adb_exe).exists():
            os.environ["ADBUTILS_ADB_PATH"] = self.adb_exe

        if not self.device:
            found = detect_adb_devices(self.adb_exe)
            if len(found) == 1:
                self.device = found[0]
            elif len(found) > 1:
                raise RuntimeError(
                    f"Multiple ADB devices found ({', '.join(found)}). "
                    "Pass --device <serial> or set adb.device in config.yaml."
                )
            else:
                raise RuntimeError(
                    "No connected ADB device found. Connect an Android phone over USB/Wi-Fi "
                    "or start an Android emulator, then set adb.device (or pass --device)."
                )

        # Network / emulator host:port endpoints need `adb connect` first
        if ":" in self.device:
            res = subprocess.run(
                [self.adb_exe, "connect", self.device],
                capture_output=True,
                text=True,
                timeout=10,
            )
            out = (res.stdout or "") + (res.stderr or "")
            if "connected" not in out.lower() and "already" not in out.lower():
                raise RuntimeError(f"ADB connect failed ({self.device}): {out.strip()}")

        import uiautomator2 as u2

        self.d = u2.connect(self.device)
        self.width, self.height = self.d.window_size()

    def read_clipboard(self) -> str:
        """Read Android clipboard via uiautomator2, falling back to host OS clipboard sync."""
        if self.d is not None:
            try:
                val = (self.d.clipboard or "").strip()
                if val:
                    return val
            except Exception:
                pass
        return get_host_clipboard()

    def clear_clipboard(self) -> None:
        clear_host_clipboard()
        if self.d is not None:
            try:
                self.d.set_clipboard("")
            except Exception:
                pass

    def screencap_bytes(
        self, max_width: int = 540, jpeg_quality: int = 78, save_path: Optional[Path] = None
    ) -> bytes:
        """Capture screenshot directly via uiautomator2 and compress to JPEG bytes."""
        img = self.d.screenshot().convert("RGB")
        if max_width and img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, int(img.height * ratio)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()
        if save_path:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(jpeg_bytes)
        return jpeg_bytes

    def dump_xml(self, retries: int = 2) -> ET.Element:
        """Instant live UI hierarchy dump via uiautomator2 (~0.09s, never hangs on video playback)."""
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                xml_text = self.d.dump_hierarchy()
                start = xml_text.find("<?xml")
                if start == -1:
                    start = xml_text.find("<hierarchy")
                if start != -1:
                    return ET.fromstring(xml_text[start:])
            except Exception as exc:
                last_err = exc
            if attempt < retries - 1:
                time.sleep(0.4)
        raise RuntimeError(f"u2.dump_hierarchy failed: {last_err}")

    def open_instagram(self) -> None:
        self.d.app_start("com.instagram.android")
        time.sleep(2.2)

    def press_back(self) -> None:
        self.d.press("back")

    def parse_reel_screen(self, root: Optional[ET.Element] = None) -> ReelSnapshot:
        if root is None:
            root = self.dump_xml()
        snap = ReelSnapshot()

        for node in root.iter("node"):
            pkg = node.attrib.get("package") or ""
            if pkg == "com.instagram.android":
                snap.in_instagram = True
            rid = (node.attrib.get("resource-id") or "").replace("com.instagram.android:id/", "ig:")
            text = (node.attrib.get("text") or "").strip()
            desc = (node.attrib.get("content-desc") or "").strip()
            clickable = node.attrib.get("clickable") == "true"
            bounds = parse_bounds(node.attrib.get("bounds", ""))

            low_t, low_d = text.lower(), desc.lower()
            if low_t in ("реклама", "sponsored") or low_d in ("реклама", "sponsored"):
                snap.is_ad = True

            if rid == "ig:background_dimmer":
                snap.has_overlay = True
                if bounds:
                    snap.dimmer_bounds = bounds
            elif rid in ("ig:layout_comment_thread_edittext_multiline", "ig:link_tracking_disclosure_text_view"):
                snap.has_overlay = True

            if rid == "ig:clips_tab" and bounds:
                snap.clips_tab_bounds = bounds
            elif rid == "ig:search_tab" and bounds:
                snap.search_tab_bounds = bounds
            elif rid == "ig:action_bar_search_edit_text" and bounds:
                snap.search_edit_bounds = bounds
            elif rid in ("ig:search_tab_bar_layout", "ig:grid_card_layout_container"):
                snap.is_search_results = True
            elif rid == "ig:comment_composer_text_view":
                snap.is_search_reel = True

            if clickable and bounds and not snap.top_left_back_bounds:
                x1, y1, x2, y2 = bounds
                if x1 < 120 and y1 < 220 and x2 < 240 and y2 < 260:
                    if ("back" in rid.lower()) or ("назад" in low_d) or ("back" in low_d):
                        snap.top_left_back_bounds = bounds

            if rid in ("ig:clips_media_component", "ig:clips_video_container"):
                snap.is_reels_screen = True
                if rid == "ig:clips_video_container" and bounds:
                    snap.video_bounds = bounds
            elif rid == "ig:clips_author_username":
                snap.author = text or desc
            elif rid == "ig:inline_follow_button":
                if desc:
                    snap.author_bio = re.sub(r"^(Подписаться на|Follow)\s+", "", desc).strip()
            elif rid == "ig:clips_caption_component":
                # ONLY extract caption inside ig:clips_caption_component (never touch audio track bar)
                for child in node.iter("node"):
                    c_desc = (child.attrib.get("content-desc") or "").strip()
                    c_text = (child.attrib.get("text") or "").strip()
                    c_bounds = parse_bounds(child.attrib.get("bounds", ""))
                    candidate = c_desc or c_text
                    if candidate and c_bounds and len(candidate) > len(snap.caption_preview):
                        snap.caption_preview = candidate
                        snap.caption_bounds = c_bounds
            elif rid == "ig:like_button" and bounds:
                snap.like_bounds = bounds
            elif rid == "ig:like_count":
                snap.likes = parse_metric_int(text or desc)
            elif rid == "ig:comment_count":
                snap.comments_count = parse_metric_int(text or desc)
            elif rid == "ig:repost_count":
                snap.reposts = parse_metric_int(text or desc)
            elif rid == "ig:direct_share_button" and bounds:
                snap.share_bounds = bounds
            elif rid == "ig:ufi_text_component":
                snap.shares = parse_metric_int(text or desc)
            elif rid == "ig:save_button" and bounds:
                snap.save_bounds = bounds
            elif rid == "ig:save_count":
                snap.saves = parse_metric_int(text or desc)

        if not snap.caption_full:
            snap.caption_full = snap.caption_preview
        return snap

    def human_tap(self, bounds: tuple[int, int, int, int]) -> tuple[int, int]:
        x1, y1, x2, y2 = bounds
        w, h = max(1, x2 - x1), max(1, y2 - y1)
        tx = random.randint(x1 + int(w * 0.22), x2 - int(w * 0.22))
        ty = random.randint(y1 + int(h * 0.22), y2 - int(h * 0.22))
        self.d.click(tx, ty)
        return tx, ty

    def recover_to_reels(self, snap: ReelSnapshot) -> str:
        """Safely return to Instagram Reels tab without sending blind Back that closes the app."""
        if not snap.in_instagram:
            self.open_instagram()
            return "reopened Instagram"

        if snap.has_overlay:
            if snap.dimmer_bounds and (snap.dimmer_bounds[3] - snap.dimmer_bounds[1]) > 80:
                d = snap.dimmer_bounds
                self.human_tap((d[0], d[1], d[2], min(d[3], int(self.height * 0.35))))
                time.sleep(0.75)
                return "dismissed dimmer overlay"
            if snap.video_bounds and snap.video_bounds[3] < int(self.height * 0.65):
                self.human_tap(snap.video_bounds)
                time.sleep(0.75)
                return "collapsed caption/comments sheet"
            self.press_back()
            time.sleep(0.75)
            return "closed overlay via Back"

        if not snap.is_reels_screen:
            if snap.top_left_back_bounds:
                self.human_tap(snap.top_left_back_bounds)
                time.sleep(0.9)
                return "tapped top-left Back arrow"
            if snap.clips_tab_bounds:
                self.human_tap(snap.clips_tab_bounds)
                time.sleep(1.1)
                return "tapped Reels tab icon"

        return "no action"

    def open_reels_feed(self) -> bool:
        """Navigate cleanly to the main Instagram Reels feed (leaving any search-opened Reel first)."""
        for _ in range(7):
            snap = self.parse_reel_screen()
            if not snap.in_instagram:
                self.open_instagram()
                time.sleep(1.2)
                continue
            if snap.has_overlay:
                self.recover_to_reels(snap)
                continue
            if snap.is_reels_screen and not snap.is_search_reel:
                return True
            if snap.clips_tab_bounds:
                self.human_tap(snap.clips_tab_bounds)
                time.sleep(1.4)
                continue
            if snap.top_left_back_bounds:
                self.human_tap(snap.top_left_back_bounds)
                time.sleep(1.0)
                continue
            if snap.is_reels_screen and snap.is_search_reel:
                self.press_back()
                time.sleep(1.1)
                continue
            self.press_back()
            time.sleep(1.0)
        return self.parse_reel_screen().is_reels_screen

    def open_first_search_reel_card(self, root: Optional[ET.Element] = None, pick_random_top: bool = True) -> bool:
        """Tap a visible Reels card on Instagram's Search Results grid to enter the Reels player."""
        if root is None:
            root = self.dump_xml()
        reel_cards: list[tuple[int, int, int, int]] = []
        fallback_cards: list[tuple[int, int, int, int]] = []

        for node in root.iter("node"):
            rid = (node.attrib.get("resource-id") or "").replace("com.instagram.android:id/", "ig:")
            if rid != "ig:grid_card_layout_container":
                continue
            b = parse_bounds(node.attrib.get("bounds", ""))
            if not b:
                continue
            x1, y1, x2, y2 = b
            h = y2 - y1
            if h < 180 or y1 < 160 or y2 > self.height - 60:
                continue
            desc = (node.attrib.get("content-desc") or "").lower()
            if "reel" in desc or "video" in desc or "видео" in desc:
                reel_cards.append(b)
            elif h >= 220:
                fallback_cards.append(b)

        candidates = reel_cards or fallback_cards
        if not candidates:
            return False
        pool = candidates[: min(3, len(candidates))] if pick_random_top else candidates[:1]
        chosen = random.choice(pool)
        self.human_tap(chosen)
        time.sleep(1.9)
        return self.parse_reel_screen().is_reels_screen

    def search_and_open_reels(self, query: str) -> bool:
        """Open Instagram Search, enter query (any Unicode text), and tap into a Reels search result."""
        query = (query or "").strip()
        if not query:
            return False

        reached_search = False
        for _ in range(7):
            snap = self.parse_reel_screen()
            if not snap.in_instagram:
                self.open_instagram()
                time.sleep(1.2)
                continue
            if snap.has_overlay:
                self.recover_to_reels(snap)
                continue
            if snap.search_edit_bounds:
                reached_search = True
                break
            if snap.search_tab_bounds:
                self.human_tap(snap.search_tab_bounds)
                time.sleep(1.3)
                continue
            if snap.top_left_back_bounds:
                self.human_tap(snap.top_left_back_bounds)
                time.sleep(1.0)
                continue
            self.press_back()
            time.sleep(1.1)

        if not reached_search:
            print(f"  [IG SEARCH WARN] Could not locate Instagram search bar for query={query!r}")
            return False

        el = self.d(resourceId="com.instagram.android:id/action_bar_search_edit_text")
        if not el.exists(timeout=3.0):
            return False
        el.click()
        time.sleep(0.9)
        el2 = self.d(resourceId="com.instagram.android:id/action_bar_search_edit_text")
        if not el2.exists(timeout=2.5):
            return False
        el2.set_text(query)
        time.sleep(0.7)
        self.d.press("enter")

        deadline = time.time() + 7.5
        while time.time() < deadline:
            time.sleep(1.1)
            try:
                root = self.dump_xml()
            except Exception:
                continue
            has_grid = any(
                (n.attrib.get("resource-id") or "").endswith("grid_card_layout_container")
                for n in root.iter("node")
            )
            if has_grid:
                if self.open_first_search_reel_card(root, pick_random_top=True):
                    return True
                self.human_swipe_next()
                time.sleep(1.2)
                if self.open_first_search_reel_card(pick_random_top=True):
                    return True
                return False

        print(f"  [IG SEARCH WARN] Search results grid did not load for query={query!r}")
        return False

    def expand_and_read_caption(self, snap: ReelSnapshot) -> ReelSnapshot:
        """Tap the left side of caption (avoiding #/@ links), read full caption + comments, then collapse."""
        if not snap.caption_bounds:
            return snap
        preview_head = (snap.caption_preview or "").lstrip()[:22]
        if "#" in preview_head or "@" in preview_head:
            return snap

        x1, y1, x2, y2 = snap.caption_bounds
        left_end = min(x2 - 20, x1 + max(40, int((x2 - x1) * 0.15)))
        tx = random.randint(x1 + 10, max(x1 + 12, left_end))
        ty = random.randint(y1 + max(4, int((y2 - y1) * 0.22)), y2 - max(4, int((y2 - y1) * 0.22)))
        self.d.click(tx, ty)
        time.sleep(random.uniform(1.0, 1.4))

        try:
            root = self.dump_xml()
        except Exception:
            return snap

        after_snap = self.parse_reel_screen(root)
        if not after_snap.is_reels_screen:
            action_taken = self.recover_to_reels(after_snap)
            print(f"  [WARN] Left Reels after caption tap -> {action_taken}")
            return snap

        sheet_open = False
        video_top_bounds: Optional[tuple[int, int, int, int]] = None
        comments: list[str] = []

        for node in root.iter("node"):
            rid = (node.attrib.get("resource-id") or "").replace("com.instagram.android:id/", "ig:")
            text = (node.attrib.get("text") or "").strip()
            bounds = parse_bounds(node.attrib.get("bounds", ""))

            if rid == "ig:layout_comment_thread_edittext_multiline":
                sheet_open = True
            if rid == "ig:clips_video_container" and bounds and bounds[3] < int(self.height * 0.65):
                video_top_bounds = bounds
                sheet_open = True

            if not text:
                continue

            m_ru = re.match(r'^Пользователь\s+(\S+)\s+оставил комментарий:\s*"(.*)"$', text, re.DOTALL)
            m_en = re.match(r'^(\S+)\s+commented:\s*"(.*)"$', text, re.DOTALL)
            m = m_en or m_ru
            if m:
                user, body = m.group(1).strip(), m.group(2).strip()
                if snap.author and user.lower() == snap.author.lower() and not (
                    snap.caption_full and len(snap.caption_full) > len(body)
                ):
                    snap.caption_full = body
                elif len(comments) < 5:
                    comments.append(f"@{user}: {body}")
            elif (
                sheet_open
                and bounds
                and bounds[0] < 200
                and bounds[1] > int(self.height * 0.50)
                and bounds[3] < int(self.height * 0.72)
            ):
                if (
                    not snap.post_date
                    and len(text) <= 28
                    and re.search(r"\d", text)
                    and not text.startswith(("Comments", "Likes", "Views", "Комментарии", "Нравится", "Число"))
                ):
                    snap.post_date = text

        snap.top_comments = comments

        if sheet_open:
            if video_top_bounds:
                self.human_tap(video_top_bounds)
            else:
                self.human_tap(
                    (int(self.width * 0.30), int(self.height * 0.12), int(self.width * 0.70), int(self.height * 0.32))
                )
            time.sleep(random.uniform(0.6, 0.95))
            try:
                check = self.dump_xml()
                still_open = any(
                    (n.attrib.get("resource-id") or "").endswith("layout_comment_thread_edittext_multiline")
                    for n in check.iter("node")
                )
                if still_open:
                    self.press_back()
                    time.sleep(0.55)
            except Exception:
                pass

        return snap

    def copy_reel_link(self, snap: ReelSnapshot, last_url: Optional[str] = None) -> Optional[str]:
        """Tap Share -> 'Copy link' / 'Копировать ссылку' and read clean Reel URL (with stale-clipboard retry)."""
        if not snap.share_bounds:
            return None

        for attempt in range(2):
            self.clear_clipboard()
            self.human_tap(snap.share_bounds)
            time.sleep(random.uniform(0.95, 1.35))

            copy_bounds: Optional[tuple[int, int, int, int]] = None
            try:
                root = self.dump_xml()
                for node in root.iter("node"):
                    desc = (node.attrib.get("content-desc") or "").strip().lower()
                    text = (node.attrib.get("text") or "").strip().lower()
                    bounds = parse_bounds(node.attrib.get("bounds", ""))
                    if bounds and (
                        "copy link" in desc
                        or "copy link" in text
                        or "копировать ссылку" in desc
                        or "копировать ссылку" in text
                    ):
                        copy_bounds = bounds
                        if (node.attrib.get("resource-id") or "").endswith(":id/button"):
                            break
            except Exception:
                return None

            if not copy_bounds:
                after = self.parse_reel_screen(root)
                self.recover_to_reels(after)
                return None

            self.human_tap(copy_bounds)

            url: Optional[str] = None
            for _ in range(4):
                time.sleep(0.5)
                raw_clip = self.read_clipboard()
                cand = clean_instagram_url(raw_clip)
                if cand and (not last_url or cand != last_url):
                    url = cand
                    break

            try:
                after_snap = self.parse_reel_screen()
                if after_snap.has_overlay:
                    self.recover_to_reels(after_snap)
            except Exception:
                pass

            if url:
                return url
            if attempt == 0 and last_url:
                print("  [LINK RETRY] Clipboard returned empty or duplicate of previous URL -> retrying once...")
                time.sleep(0.6)

        return None

    def human_swipe_next(self) -> dict[str, int]:
        """Perform an organic curved Bezier right-thumb upward swipe via uiautomator2."""
        style = random.choices(["normal", "quick_flick", "lazy_drag"], weights=[0.55, 0.30, 0.15])[0]
        x1 = random.randint(int(self.width * 0.46), int(self.width * 0.80))
        y1 = random.randint(int(self.height * 0.68), int(self.height * 0.80))
        x2 = max(120, min(self.width - 100, x1 + random.randint(-140, 70)))

        if style == "quick_flick":
            y2 = random.randint(int(self.height * 0.22), int(self.height * 0.36))
            steps = random.randint(6, 8)
            step_sec = random.uniform(0.014, 0.022)
        elif style == "lazy_drag":
            y2 = random.randint(int(self.height * 0.15), int(self.height * 0.26))
            steps = random.randint(10, 14)
            step_sec = random.uniform(0.024, 0.036)
        else:
            y2 = random.randint(int(self.height * 0.18), int(self.height * 0.33))
            steps = random.randint(8, 11)
            step_sec = random.uniform(0.018, 0.028)

        cx = (x1 + x2) / 2 + random.randint(-75, 55)
        cy = (y1 + y2) / 2 + random.randint(-40, 40)
        pts = bezier_points((x1, y1), (cx, cy), (x2, y2), steps=steps)
        self.d.swipe_points(pts, step_sec)

        return {
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": int(round(steps * step_sec * 1000)),
        }

    def pause_playback(self, go_home: bool = True) -> None:
        """Stop/pause active Reel playback at end of session without muting audio."""
        try:
            self.d.shell("input keyevent 127")  # KEYCODE_MEDIA_PAUSE
        except Exception:
            pass
        if go_home:
            try:
                self.d.press("home")
            except Exception:
                pass


# Backwards-compatible alias
MuMuADBController = AndroidADBController
