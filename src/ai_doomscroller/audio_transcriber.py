"""Local spoken-word audio transcriber for Instagram Reels (scrcpy live playback + yt-dlp fallback + faster-whisper).

Designed for Stage-3 multimodal verification:
- Primary mode (`scrcpy`): captures live Android playback audio directly over ADB
  (`scrcpy --audio-source=playback --no-video --no-window --no-audio-playback`), working even
  when the device/emulator is muted on the host, with ZERO HTTP requests to Instagram (zero HTTP 429).
- Fallback mode (`yt_dlp`): downloads audio-only stream via yt-dlp with strict timeout and
  automatic circuit-breaker cooldown on rate limits.
- Decodes directly to 16 kHz mono float32 PCM via `ffmpeg` (avoids PyAV version conflicts).
- Transcribes locally with `faster-whisper` + Silero VAD (CUDA GPU with automatic CPU int8 fallback,
  plus optional shared local Whisper HTTP server support to reuse one model across processes).
"""

from __future__ import annotations

import json
import os
import shutil
import site
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np

_CUDA_DLLS_REGISTERED = False


def register_nvidia_cuda_dlls() -> None:
    """Register pip-installed NVIDIA CUDA 12 DLL directories (cublas/cudnn/nvrtc) on Windows."""
    global _CUDA_DLLS_REGISTERED
    if _CUDA_DLLS_REGISTERED:
        return
    _CUDA_DLLS_REGISTERED = True

    if os.name != "nt":
        return

    candidates: list[Path] = []
    search_roots = [Path(sp) for sp in site.getsitepackages()]
    try:
        search_roots.append(Path(site.getusersitepackages()))
    except Exception:
        pass

    for base in search_roots:
        for rel in (
            Path("nvidia/cublas/bin"),
            Path("nvidia/cudnn/bin"),
            Path("nvidia/cuda_nvrtc/bin"),
        ):
            p = base / rel
            if p.is_dir() and p not in candidates:
                candidates.append(p)

    current_path = os.environ.get("PATH", "")
    for d in candidates:
        d_str = str(d)
        try:
            os.add_dll_directory(d_str)
        except Exception:
            pass
        if d_str not in current_path:
            current_path = d_str + os.pathsep + current_path
    os.environ["PATH"] = current_path


def resolve_proxy(explicit_proxy: str = "") -> str:
    if explicit_proxy and explicit_proxy.strip():
        return explicit_proxy.strip()
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return ""


def resolve_scrcpy_executable(explicit_path: str = "") -> str:
    """Locate scrcpy from explicit config, system PATH, or optional local ./tools/scrcpy folder."""
    cand = (explicit_path or "").strip()
    if cand:
        if Path(cand).exists():
            return cand
        found = shutil.which(cand)
        if found:
            return found
        return cand

    found = shutil.which("scrcpy")
    if found:
        return found

    exe_name = "scrcpy.exe" if os.name == "nt" else "scrcpy"
    local_tool = Path.cwd() / "tools" / "scrcpy" / exe_name
    if local_tool.exists():
        return str(local_tool)
    return "scrcpy"


@dataclass
class TranscriptResult:
    ok: bool
    text: str = ""
    language: str = ""
    language_prob: float = 0.0
    duration_sec: float = 0.0
    download_sec: float = 0.0
    transcribe_sec: float = 0.0
    error: str = ""


class ReelAudioTranscriber:
    """Captures Instagram Reel spoken audio (via scrcpy or yt-dlp) and transcribes locally with faster-whisper."""

    def __init__(self, cfg: Optional[dict[str, Any]] = None) -> None:
        cfg = cfg or {}
        self.model_name = str(cfg.get("model", "large-v3-turbo"))
        self.device = str(cfg.get("device", "cuda"))
        self.compute_type = str(cfg.get("compute_type", "float16"))
        self.beam_size = int(cfg.get("beam_size", 1))
        self.vad_filter = bool(cfg.get("vad_filter", True))
        self.max_audio_sec = float(cfg.get("max_audio_sec", 120.0))
        self.download_timeout_sec = float(cfg.get("download_timeout_sec", 16.0))
        self.cookies_file = str(cfg.get("cookies_file", "") or "").strip()
        self.proxy = str(cfg.get("proxy", "") or "").strip()
        self.cooldown_after_errors = int(cfg.get("cooldown_after_errors", 4))
        self.cooldown_sec = float(cfg.get("cooldown_sec", 600.0))

        # Live Android playback audio capture via scrcpy (Android 11+, zero Instagram 429)
        self.source = str(cfg.get("source", "scrcpy")).strip().lower()
        self.scrcpy_exe = resolve_scrcpy_executable(str(cfg.get("scrcpy_exe") or ""))
        self.adb_exe = str(cfg.get("adb_exe") or "")
        self.adb_device = str(cfg.get("adb_device") or "")
        self.scrcpy_record_sec = float(cfg.get("scrcpy_record_sec", 15.0))
        self.scrcpy_audio_source = str(cfg.get("scrcpy_audio_source", "playback"))

        # Optional shared local Whisper HTTP server (avoids loading duplicate model weights into VRAM)
        self.shared_server_url = str(cfg.get("shared_server_url", "") or "").strip().rstrip("/")
        self._no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._using_shared_server = False

        self._model: Any = None
        self._consecutive_errors = 0
        self._cooldown_until = 0.0

    def _shared_server_health(self, timeout: float = 0.35) -> Optional[dict[str, Any]]:
        if not self.shared_server_url:
            return None
        try:
            req = urllib.request.Request(f"{self.shared_server_url}/health", method="GET")
            with self._no_proxy_opener.open(req, timeout=timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if isinstance(data, dict) and data.get("ok"):
                        return data
        except Exception:
            return None
        return None

    def _transcribe_via_shared_server(self, audio: np.ndarray) -> Optional[TranscriptResult]:
        if not self.shared_server_url:
            return None
        params = urllib.parse.urlencode(
            {
                "format": "pcm_f32le",
                "beam_size": str(self.beam_size),
                "vad_filter": "1" if self.vad_filter else "0",
            }
        )
        url = f"{self.shared_server_url}/transcribe?{params}"
        payload = np.ascontiguousarray(audio, dtype=np.float32).tobytes()
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/octet-stream"},
        )
        t0 = time.time()
        try:
            with self._no_proxy_opener.open(req, timeout=90.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return TranscriptResult(
                ok=bool(data.get("ok")),
                text=str(data.get("text") or ""),
                language=str(data.get("language") or ""),
                language_prob=float(data.get("language_prob") or 0.0),
                duration_sec=float(data.get("duration_sec") or 0.0),
                transcribe_sec=float(data.get("transcribe_sec") or round(time.time() - t0, 2)),
                error=str(data.get("error") or ""),
            )
        except Exception as exc:
            print(f"[WHISPER WARN] Shared server request failed ({exc}); falling back to local model...")
            self._using_shared_server = False
            return None

    def is_in_cooldown(self) -> bool:
        return time.time() < self._cooldown_until

    def cooldown_remaining_sec(self) -> float:
        return max(0.0, self._cooldown_until - time.time())

    def preload(self) -> None:
        """Connect to shared local Whisper server if configured/running, else load faster-whisper locally."""
        if self._model is not None:
            return

        health = self._shared_server_health(timeout=0.4)
        if health is not None:
            wait_deadline = time.time() + 30.0
            while health and health.get("loading") and not health.get("loaded") and time.time() < wait_deadline:
                time.sleep(0.4)
                health = self._shared_server_health(timeout=0.5)
            if health is not None:
                if not self._using_shared_server:
                    print(
                        f"[WHISPER] Connected to shared local server ({self.shared_server_url}, "
                        f"model={health.get('model')}, device={health.get('device')})"
                    )
                self._using_shared_server = True
                return

        self._using_shared_server = False
        register_nvidia_cuda_dlls()
        import faster_whisper

        t0 = time.time()
        try:
            self._model = faster_whisper.WhisperModel(
                self.model_name,
                device=self.device,
                compute_type=self.compute_type,
            )
            print(
                f"[WHISPER] Loaded '{self.model_name}' on {self.device} ({self.compute_type}) "
                f"in {time.time() - t0:.2f}s"
            )
        except Exception as exc:
            if self.device != "cpu":
                print(f"[WHISPER WARN] Failed to load on {self.device} ({exc}); falling back to CPU int8...")
                self.device = "cpu"
                self.compute_type = "int8"
                self._model = faster_whisper.WhisperModel(
                    self.model_name,
                    device="cpu",
                    compute_type="int8",
                )
                print(f"[WHISPER] Loaded '{self.model_name}' on CPU (int8) in {time.time() - t0:.2f}s")
            else:
                raise

    def _download_media(self, url: str, tmp_dir: Path) -> Path:
        out_tpl = str(tmp_dir / "reel.%(ext)s")
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--quiet",
            "--no-warnings",
            "--socket-timeout",
            "8",
            "--retries",
            "1",
            "-f",
            "bestaudio[ext=m4a]/bestaudio/best[height<=480]/best",
            "-o",
            out_tpl,
        ]
        proxy = resolve_proxy(self.proxy)
        if proxy:
            cmd.extend(["--proxy", proxy])
        if self.cookies_file and Path(self.cookies_file).exists():
            cmd.extend(["--cookies", self.cookies_file])
        cmd.append(url)

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self.download_timeout_sec,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise RuntimeError(f"yt-dlp failed: {err[:220]}")

        files = [p for p in tmp_dir.iterdir() if p.is_file() and p.stat().st_size > 1024]
        if not files:
            raise RuntimeError("yt-dlp produced no media file")
        return files[0]

    def _decode_ffmpeg(self, media_path: Path) -> np.ndarray:
        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            raise RuntimeError("ffmpeg not found on PATH. Install ffmpeg to enable audio transcription.")
        cmd = [
            ffmpeg_exe,
            "-v",
            "error",
            "-i",
            str(media_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
        ]
        if self.max_audio_sec > 0:
            cmd.extend(["-t", str(int(self.max_audio_sec))])
        cmd.extend(["-f", "f32le", "-"])

        raw = subprocess.check_output(cmd, timeout=15)
        if not raw:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(raw, dtype=np.float32)

    def transcribe_file(self, media_path: Path) -> TranscriptResult:
        self.preload()
        t_tr = time.time()
        try:
            audio = self._decode_ffmpeg(media_path)
            if audio.size < 4000:  # < 0.25s audio
                return TranscriptResult(ok=False, error="empty_or_silent_audio")
            peak = float(np.max(np.abs(audio)))
            if peak < 0.0005:
                return TranscriptResult(ok=False, error="silent_audio_track")

            if self._using_shared_server or (self._model is None and self._shared_server_health(timeout=0.25) is not None):
                self._using_shared_server = True
                remote_res = self._transcribe_via_shared_server(audio)
                if remote_res is not None:
                    return remote_res
                if self._model is None:
                    self.preload()

            segs, info = self._model.transcribe(
                audio,
                vad_filter=self.vad_filter,
                condition_on_previous_text=False,
                beam_size=self.beam_size,
            )
            parts = [s.text.strip() for s in segs if s.text and s.text.strip()]
            text = " ".join(parts).strip()
            tr_sec = round(time.time() - t_tr, 2)
            if not text:
                return TranscriptResult(
                    ok=False,
                    language=getattr(info, "language", "") or "",
                    duration_sec=round(float(getattr(info, "duration", 0.0) or 0.0), 1),
                    transcribe_sec=tr_sec,
                    error="no_speech_detected",
                )
            return TranscriptResult(
                ok=True,
                text=text,
                language=getattr(info, "language", "") or "",
                language_prob=round(float(getattr(info, "language_probability", 0.0) or 0.0), 3),
                duration_sec=round(float(getattr(info, "duration", 0.0) or 0.0), 1),
                transcribe_sec=tr_sec,
            )
        except Exception as exc:
            return TranscriptResult(
                ok=False,
                transcribe_sec=round(time.time() - t_tr, 2),
                error=f"whisper_error: {str(exc)[:200]}",
            )

    def transcribe_url(self, url: str) -> TranscriptResult:
        if not url:
            return TranscriptResult(ok=False, error="empty_url")
        if self.is_in_cooldown():
            rem = int(self.cooldown_remaining_sec())
            return TranscriptResult(ok=False, error=f"audio_cooldown ({rem}s left)")

        t_dl = time.time()
        try:
            with tempfile.TemporaryDirectory(prefix="radar_audio_") as td:
                media_path = self._download_media(url, Path(td))
                dl_sec = round(time.time() - t_dl, 2)
                res = self.transcribe_file(media_path)
                res.download_sec = dl_sec
            self._consecutive_errors = 0
            return res
        except Exception as exc:
            dl_sec = round(time.time() - t_dl, 2)
            self._consecutive_errors += 1
            if self._consecutive_errors >= self.cooldown_after_errors:
                self._cooldown_until = time.time() + self.cooldown_sec
                print(
                    f"  [AUDIO COOLDOWN] {self._consecutive_errors} consecutive yt-dlp errors -> "
                    f"pausing audio for {int(self.cooldown_sec)}s"
                )
            return TranscriptResult(ok=False, download_sec=dl_sec, error=str(exc)[:220])

    def transcribe_scrcpy(self, duration_sec: Optional[float] = None) -> TranscriptResult:
        """Capture live Android playback audio over ADB via scrcpy (works even when device/host is muted)."""
        scrcpy_bin = self.scrcpy_exe
        if not (Path(scrcpy_bin).exists() or shutil.which(scrcpy_bin)):
            return TranscriptResult(
                ok=False,
                error=f"scrcpy_not_found: {scrcpy_bin} (install scrcpy >= 2.0 or set audio_whisper.scrcpy_exe)",
            )

        rec_sec = max(3, int(round(duration_sec if duration_sec is not None else self.scrcpy_record_sec)))
        env = os.environ.copy()
        if self.adb_exe and Path(self.adb_exe).exists():
            env["ADB"] = self.adb_exe

        t_rec = time.time()
        try:
            with tempfile.TemporaryDirectory(prefix="radar_scrcpy_") as td:
                wav_path = Path(td) / "clip.wav"
                cmd = [
                    scrcpy_bin,
                    "--no-video",
                    "--no-window",
                    "--no-audio-playback",
                    f"--audio-source={self.scrcpy_audio_source}",
                    "--audio-codec=raw",
                    f"--time-limit={rec_sec}",
                    f"--record={wav_path}",
                ]
                if self.adb_device:
                    cmd[1:1] = ["-s", self.adb_device]

                proc = subprocess.run(
                    cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=rec_sec + 14.0,
                    encoding="utf-8",
                    errors="replace",
                )
                rec_elapsed = round(time.time() - t_rec, 2)
                if not wav_path.exists() or wav_path.stat().st_size < 8192:
                    err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
                    return TranscriptResult(
                        ok=False,
                        download_sec=rec_elapsed,
                        error=f"scrcpy_no_audio: {err[-200:]}",
                    )
                res = self.transcribe_file(wav_path)
                res.download_sec = rec_elapsed
                return res
        except Exception as exc:
            return TranscriptResult(
                ok=False,
                download_sec=round(time.time() - t_rec, 2),
                error=f"scrcpy_error: {str(exc)[:200]}",
            )


# Backwards-compatible alias
ReelWhisperTranscriber = ReelAudioTranscriber
