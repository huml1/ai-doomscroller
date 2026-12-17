# Android Device & External Tools Setup

`ai-doomscroller` is **device-agnostic**. It communicates strictly over standard **ADB** (`uiautomator2` + optional `scrcpy`), so you can run it on a spare physical Android phone **or** any Android emulator on Windows, macOS, or Linux.

---

## Option A: Real Android Phone (Recommended — Zero Emulator Needed)

Any spare Android phone running **Android 11+** (needed for `scrcpy --audio-source=playback`; Android 9+ works with `--no-audio` or `yt_dlp`):

1. Enable **Developer Options** (`Settings → About phone → tap Build number 7 times`).
2. Enable **USB Debugging** (and **USB Debugging (Security settings)** on Xiaomi/MIUI devices so `uiautomator2` can inject touch gestures).
3. Connect via USB (or pair over Wi-Fi via `adb pair` / `adb connect <phone-ip>:<port>`).
4. Verify ADB sees your device:
   ```bash
   adb devices
   ```
5. Leave `adb.device: ""` empty in `config.yaml` — the radar auto-detects a single connected USB device.

---

## Option B: Android Emulators

Any emulator exposing ADB works out of the box. Recommended screen resolution: **900×1600** or **1080×1920** (portrait 9:16), **Android 11–15**.

| Emulator / Runtime | Platform | Typical ADB Endpoint | Notes |
| --- | --- | --- | --- |
| **Android Studio AVD** | Win / macOS / Linux | `emulator-5554` | Official Google emulator; auto-detected when `device: ""` |
| **MuMuPlayer 12 / 15** | Windows / macOS | `127.0.0.1:16416` (or `16384`) | Fast Android 12/15 images; use MuMu's bundled `adb.exe` in `adb.executable` to avoid ADB server version mismatch |
| **BlueStacks 5** | Windows / macOS | `127.0.0.1:5555` | Enable ADB in `Settings → Advanced → Android Debug Bridge` |
| **LDPlayer 9** | Windows | `emulator-5554` or `127.0.0.1:5555` | Enable ADB debugging in emulator settings |
| **Waydroid** | Linux | `192.168.240.112:5555` | Native Android container on Linux with minimal overhead |

Example `config.yaml` snippet for an emulator:

```yaml
adb:
  executable: "adb"            # or full path to emulator's bundled adb binary
  device: "127.0.0.1:16416"
```

---

## Installing `adb`, `scrcpy`, and `ffmpeg`

- **`adb`** (Android Platform-Tools): required for all modes.
- **`scrcpy` (>= 2.0)** + **`ffmpeg`**: required **only** for Stage-3 local audio transcription of Reels. (Skip both if running with `--no-audio`.)

### Windows (winget)
```powershell
winget install Google.PlatformTools
winget install Genymobile.scrcpy
winget install Gyan.FFmpeg
```

### macOS (Homebrew)
```bash
brew install android-platform-tools scrcpy ffmpeg
```

### Ubuntu / Debian
```bash
sudo apt update && sudo apt install -y adb scrcpy ffmpeg
```

---

## Pre-Flight App Setup (Inside Android)

1. Install **Instagram** (`com.instagram.android`) and optionally **Threads** (`com.instagram.barcelona`) on the Android device.
2. Sign in manually once inside the apps.
3. **Optional warm-up for a fresh account / new topic:** before running a long feed session on a cold account, manually search your target topic inside Reels (and separately inside Threads) and watch ~3 relevant videos so the recommendation feed starts on-topic. Alternatively, run with `--mode hybrid` so the radar rotates search queries automatically.
4. Run a zero-cost smoke test first:
   ```bash
   ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio
   ```
