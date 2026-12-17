# AI Doomscroller

**Пусть нейросеть думскроллит Instagram Reels и Threads за тебя — слушает речь локально (без `HTTP 429`), отсекает байты на комментарии, обучает алгоритм ленты и сохраняет только годные находки.**

> [English](README.md) | **Русский** · [Правила для ИИ-агента (`AGENTS.md`)](AGENTS.md) · [Спецификация (`llms.txt`)](llms.txt)

---

**AI Doomscroller** — автономный мультимодальный ИИ-агент и куратор ленты, который работает на **любом Android-устройстве** по ADB (старый смартфон по USB/Wi-Fi или любой эмулятор). Вместо того чтобы самому тратить часы на короткие видео — или мучиться с хрупкими веб-парсерами — агент прогоняет каждый Reels и пост в Threads через **3-ступенчатую мультимодальную воронку** (кадры + полное описание + топ-комменты + **тихая прослушка речи через `scrcpy` + локальный `faster-whisper`**), обучает рекомендации реалистичными досмотрами и быстрыми свайпами, и собирает чистые выжимки в **Markdown + JSONL**.

### Почему AI Doomscroller, а не обычные веб-парсеры?

| Критерий | Веб-парсеры (Playwright / `instagrapi` / `yt-dlp`) | **AI Doomscroller (ADB + `scrcpy`)** |
| --- | --- | --- |
| **Расшифровка речи Reels** | `yt-dlp` ловит `HTTP 429` уже после ~5–10 роликов без фермы cookies | **`scrcpy --audio-source=playback`** снимает звук прямо из Android — **0 лишних запросов к Instagram, ноль `429`** (даже без звука на ПК) |
| **Обучение алгоритма ленты** | Нельзя влиять на рекомендации | **Мгновенный свайп мусора за ~1.5–2 сек**, досмотр 14–30 сек на целевой теме, лайки/закладки в часовых лимитах |
| **Скорость чтения UI** | Хрупкий DOM или зависающий на видео `adb shell uiautomator dump` | **`uiautomator2.dump_hierarchy()` (~0.09 сек)** без зависаний на 60 FPS видео |
| **Отсев байтов на комменты** | Регулярки пропускают голосовые байты и другие языки | **Жёсткие `veto_*` правила** проверяют кадры, описание, топ-комменты И транскрипт речи Whisper |
| **Защита от эхо-камеры** | Забивает базу 15 роликами одного автора | **Пре-API `AuthorFilter`** ставит кап сохранений на автора (0 токенов/Whisper после капа) и выводит шорт-лист авторов на отдельный разбор |
| **Привязка к эмулятору** | — | **Любой Android по ADB:** старый телефон (USB/Wi-Fi), Android Studio AVD, MuMuPlayer, BlueStacks, LDPlayer, Waydroid |

---

## 3-ступенчатая мультимодальная воронка

```mermaid
flowchart TD
    A["Android-устройство по ADB (Телефон или Эмулятор)"] --> B{"Платформа"}
    B -->|Threads| T1["uiautomator2 XML (~0.09s) + Y-сортировка Jetpack Compose"]
    T1 --> T2["Пре-API фильтр: Реклама + SHA-1 дедуп + AuthorFilter"]
    T2 --> T3["Мультимодальная оценка Gemini (Текст + Скрин)"]
    T3 --> OUT["Отчёты findings.md + findings.jsonl + status.json"]

    B -->|Instagram Reels| R0["Пре-API фильтр: Реклама + SHA-1 дедуп + AuthorFilter"]
    R0 -->|Реклама / Кап автора| SWIPE["Мгновенный свайп Безье (0 API / 0 Whisper)"]
    R0 -->|Новый ролик| R1["Stage 1: 1 кадр + превью (~1.5-2 сек)"]
    R1 -->|SKIP или VETO| SWIPE
    R1 -->|WATCH / SAVE / TOP| R2["Stage 2: 2-й кадр + полное описание + топ-комменты"]
    R2 -->|SKIP| SWIPE
    R2 -->|Пограничный WATCH или SAVE/TOP| R3["Stage 3: Тихий захват звука scrcpy (0 HTTP 429) + faster-whisper"]
    R3 --> R4["Финальный вердикт с транскриптом речи (Апгрейд находок / Отсев байта)"]
    R4 -->|WATCH| DWELL["Органичный досмотр (обучение ленты)"]
    R4 -->|SAVE / TOP| ENG["Досмотр + опциональный лайк/закладка + Copy Link"]
    ENG --> OUT
```

### Реальные замеры из боевого прогона

На 3-часовом гибридном прогоне (`Threads + Reels`, лента + поиск) на одной видеокарте RTX 3060 (`faster-whisper large-v3`, `gemini-decision-1`):
- **185 годных находок** (`70 Threads` / `115 Reels`) со ссылками, метриками и скриншотами.
- **112 из 115 Reels с расшифровкой речи** (`97.4%`) через тихий `scrcpy` — **0 ошибок `HTTP 429`**.
- **`AuthorFilter`** поднял число уникальных авторов Reels с **12 до 55** за сессию и отсёк **40 повторных роликов** ещё до вызова API и Whisper.

---

## Рекомендуемый способ: запуск через ИИ-агента (Claude Code / Codex / Antigravity / Cursor)

Хотя `ai-doomscroller` работает и как обычный CLI, **удобнее всего использовать его внутри агентного харнесса** — **Claude Code**, **OpenAI Codex**, **Antigravity**, **Cursor** или **OpenCode**, где ИИ-агент выступает **оркестратором**.

В репозитории уже вшиты нативные правила и скилл для агентов:
- [`AGENTS.md`](AGENTS.md) — подхватывается автоматически в **Codex**, **Antigravity**, **Cursor** и **OpenCode**
- [`CLAUDE.md`](CLAUDE.md) — подхватывается автоматически в **Claude Code**
- [`.agents/skills/ai-doomscroller/SKILL.md`](.agents/skills/ai-doomscroller/SKILL.md) — переносимый Agent Skill

**Зачем управлять через агента?**
Тебе не нужно руками писать YAML-рубрики, искать порты ADB, следить за логами и разгребать 150+ строк JSONL. Просто открой репу в Claude Code / Codex / Antigravity и напиши обычным текстом:

> *«Проверь мой ADB и `scrcpy`, собери рубрику под поиск реальных кейсов роста SaaS и аутрича (с жёстким вето на байты в комментах), запусти 30-минутный гибридный прогон Reels + Threads, следи за `status.json`, а в конце сделай выжимку топ-10 находок со ссылками и цитатами из Whisper.»*

Агент сам проведёт preflight-проверку, напишет YAML-рубрику, запустит прогон, проконтролирует heartbeat в `data/radar_latest_status.json`, соберёт структурированную выжимку из `findings.jsonl` и подкрутит пороги/`skip_authors` перед следующим запуском.

---

## Быстрый старт

### 1. Требования
- **Python 3.10+**
- **Любое Android-устройство** с авторизованным Instagram (и опционально Threads): реальный смартфон по USB/Wi-Fi или эмулятор (Android 11+ для захвата звука `scrcpy`). Подробная настройка — в [`docs/android-setup.md`](docs/android-setup.md).
- **`adb`**, а для Stage-3 расшифровки речи — **`scrcpy` (>= 2.0)** и **`ffmpeg`** (без них можно запускать с `--no-audio`):
  - Windows: `winget install Google.PlatformTools Genymobile.scrcpy Gyan.FFmpeg`
  - macOS: `brew install android-platform-tools scrcpy ffmpeg`
  - Linux: `sudo apt install -y adb scrcpy ffmpeg`
- **API-ключ Gemini** из [Google AI Studio](https://aistudio.google.com/).

### 2. Установка

```bash
git clone https://github.com/huml1/ai-doomscroller.git
cd ai-doomscroller

# Полная установка (ADB + Gemini + локальный faster-whisper)
pip install -e ".[audio]"

# Лёгкая установка без локальной расшифровки аудио:
# pip install -e .
```

### 3. Настройка

```bash
cp .env.example .env
cp config.example.yaml config.yaml
```

1. Укажи `GEMINI_API_KEY=...` в `.env`.
2. В `config.yaml`:
   - Оставь `adb.device: ""` для авто-определения подключённого USB-телефона/AVD, либо впиши адрес эмулятора (`127.0.0.1:16416` для MuMuPlayer, `127.0.0.1:5555` для BlueStacks/LDPlayer/Waydroid).
   - Выбери бэкенд оценки в секции `decision:`:
     - **`gemini-json`** (`gemini-2.5-flash`) — работает сразу с **любым обычным ключом Gemini API**.
     - **`gemini-decision`** (`gemini-decision-1`) — нативный Decisions API с калиброванными вероятностями.

### 4. Проверка и запуск

```bash
# 1. Тест без траты API (проверка ADB, селекторов UI и копирования ссылки)
ai-doomscroller --dry-run --test-copy-link --threads-min 1 --reels-min 1 --no-audio

# 2. Боевой гибридный прогон (Threads + Reels) на стандартном Gemini Flash
ai-doomscroller \
  --backend gemini-json \
  --model gemini-2.5-flash \
  --prompts examples/prompts/trend_radar.yaml \
  --threads-min 10 \
  --reels-min 15

# 3. Только Reels в пассивном режиме (без лайков/закладок) с полным Stage-3 аудио
ai-doomscroller --prompts examples/prompts/content_research.yaml --threads-min 0 --reels-min 20 --no-engage
```

---

## Готовые рубрики и документация

- [`examples/prompts/content_research.yaml`](examples/prompts/content_research.yaml) — ремесло видео, хуки, удержание, превью/CTR.
- [`examples/prompts/lead_discovery.yaml`](examples/prompts/lead_discovery.yaml) — поиск клиентов, аутрич-плейбуки и OSINT.
- [`examples/prompts/trend_radar.yaml`](examples/prompts/trend_radar.yaml) — ИИ-инструменты, open-source и продуктовые сигналы.
- [`docs/android-setup.md`](docs/android-setup.md) — подключение телефона и эмуляторов.
- [`docs/architecture.md`](docs/architecture.md) — технический разбор архитектуры.
- [`docs/custom-prompts.md`](docs/custom-prompts.md) — как писать свои YAML-рубрики и `veto_*` правила.
- [`examples/sample_output.md`](examples/sample_output.md) — пример готовых отчётов Markdown и JSONL.

---

## Дисклеймер и лицензия

Инструмент создан исключительно для **личного исследования контента, кураторства ленты и образовательных экспериментов**. Не предназначен для спама, массового фарминга аккаунтов или нарушения правил платформ. Лицензия **MIT** ([`LICENSE`](LICENSE)). Автор: [@huml1](https://github.com/huml1).
