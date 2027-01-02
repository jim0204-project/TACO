# 🌮 TACO

[繁體中文](README.md) | **English**

**T**rack · **A**nalyze · **C**ondense · **O**rganize: follow channels, take videos and podcasts apart, turn them into daily and weekly reports, ask questions and get reports pushed to you. Everything runs on your own PC. (Formerly Take Video Apart.)

TACO breaks down and summarizes videos with a local model (or Claude / Codex): YouTube, Instagram and TikTok links, or video files on your computer.

![TACO overview](docs/TACO_intro_en.png)

The channels and content in the picture are demo data. The picture is redrawn when the interface changes.

> **Language:** the installer, the interface and the analysis (summaries, reports, answers) are available in English and Traditional Chinese. Videos in Chinese or English are detected automatically.

## Install on a new PC

Windows only.

1. Download the single file **`Download-TACO.bat`** and double-click it. It asks which folder to install to and downloads the latest version from GitHub. No Git or GitHub account needed.
   (Or use Code → Download ZIP, unzip, and double-click `Install-TACO.bat` inside.)
2. Installation then starts by itself. It:
   - checks for the programs it needs (Python, FFmpeg, Ollama; optional Git, Tailscale, Claude Code, Codex) and offers to install what is missing or give you the download link
   - creates its own Python environment and installs the packages
   - asks which AI models to download
   - lets you choose the port (default 8765) and the language of summaries and reports
   - explains Tailscale and lets you decide whether to turn on remote access
   - asks for your own GitHub repository URL (only needed if you want to change the code; press Enter to skip)
   - creates a shortcut, with optional "start with Windows" and "restart after a crash" (both on by default; change them in Settings → System)
3. To only see what this PC is missing, run `.\Install-TACO.bat -CheckOnly` in a terminal.
4. To update later, double-click **`Update-TACO.bat`**. No Git needed; your results, settings and glossary are kept.

Keys, such as the Telegram token, are never uploaded to GitHub. On a new PC, enter them again from the old PC's `機密資料.txt`.
Analysis data (the `output` folder) is not on GitHub either; copy it back from a database backup. You don't need to move the question index `ask_index.sqlite`; TACO rebuilds it after it starts.

Required programs and models are listed in `安裝/需求清單.json`, Python packages in `requirements.txt`.

## Backup (Settings → Backup)

- **Database backup**: pick a folder, and results, mention records, the queue and settings are copied there, daily at a set time or on demand. By default it only adds and updates. Turn on "Keep only the latest copy" to delete files that are no longer on this PC after each backup (if an unusually large number would be deleted, nothing is). The question index is not backed up because it is large and changes every day, which fills a synced cloud drive; it is rebuilt from the results when needed.
- **Code backup (GitHub)**: enter your own repository URL to upload the code daily or by hand. Tracked channels, analysis data, keys and this PC's settings (`config.json`) are never uploaded.
- **Secrets list**: keys and tokens are collected in `機密資料.txt`, which stays on this PC.

## Start

Double-click the **`TACO`** shortcut:
- The interface opens at http://127.0.0.1:8765 (change the port during installation or in Settings → System)
- A tray icon appears. **Left-click** opens the interface; **right-click** shows the menu, including **Quit TACO**
- Quitting stops running work and frees the video memory used by Ollama. The Ollama service itself keeps running
- If a local model is needed and Ollama is not running, TACO starts it without a window. While it can't be reached the queue waits, and nothing is marked as failed
- To have TACO check on Ollama every minute, set `watch: true` under `personal.ollama` in `config.json`. If another program also starts Ollama, put its port in `yield_port` and TACO lets it go first
- Remote access that isn't ready yet, for example right after startup, is retried automatically

## Analyze only when the PC is idle (Settings → Run times)

Off by default. When on, analysis stops while someone uses the mouse or keyboard, and continues from the same point once the PC has been idle for the set time (default 5 minutes).

## Times without analysis (Settings → Run times)

Analysis runs all day by default. You can choose days and hours to pause, including past midnight, and optionally keep running on Taiwan stock market holidays. An episode in progress when the pause begins is stopped and redone from the start afterwards.

## Remote access (Tailscale)

With remote access on, TACO runs `tailscale serve` at startup to share the interface over HTTPS with **your own tailnet** only. It is not public, and it is turned off when you quit TACO from the tray.

- Address: `https://<your PC name>.<your tailnet>.ts.net:<port>/`. Settings → Remote access shows the real address and a QR code
- Don't need it? Turn it off on the same page, which also has setup instructions
- On your phone or laptop: install Tailscale, sign in with the same account, stay connected and open the address
- You can upload videos straight from your phone's photo library
- The PC must be on (not asleep) with TACO running

## Interface

| Page | What it does |
|---|---|
| 🏠 Overview | Paste a link to analyze, queue progress, today's videos, latest reports, recently analyzed items |
| ＋ New analysis | Paste links or drop video files, choose a profile, adjust a single run under Advanced |
| ⏳ Queue | Progress and log, move items up or remove them, pause the queue, see finished and failed items |
| 🗂 Library | Analyzed videos, podcasts and reports in one place, as a calendar by publish date or a list. Filter by source, category and channel; search titles, summaries and transcripts |
| 📡 Tracking | Channels by category, with check now, pause, settings and stop tracking |
| 💬 Ask | Ask about analyzed content and reports; answers cite their sources |
| ⚙ Settings | Profiles, glossary, report push, run times, remote access, backup, system (language, port, automatic start), storage and modules |

- **Interface language**: click "🌐 English / 繁體中文" at the bottom left (under More on a phone), or use Settings → System. The first visit follows your browser's language, and each device remembers its own choice. The tray menu and Windows notifications follow the choice made on this PC
- **Analysis language**: Settings → System chooses whether summaries, notes, reports, pushes and answers are written in English or Traditional Chinese, whatever language the video is in. It applies from the next video or report; finished ones are not changed. Stock mention records are always in Chinese
- **Video language**: detected automatically, mainly as Chinese or English. Five samples across the video are checked, and another language is chosen only when it is clear. You can also set the language in a profile
- When the video and the analysis are in different languages, the transcript is translated too, which takes longer. Turn this off in the profile if you don't need it
- **Profiles**: Standard, Fast and Deep are included; add or edit your own. Each holds the video language, speech recognition model, AI engine and reasoning effort, vision model, cookies and translation
- **Video page**: one-line summary, key points, chapters (click a time to open the original at that second), details, conclusion, notes, searchable transcript and frame descriptions
- Windows notifications appear when an analysis or report is done
- If a local model hits the length limit without finishing, usually because it is repeating itself, the answer is discarded and retried once; a second failure follows the normal retry steps

## Track YouTube channels

Tracking → "＋ Track", then paste a channel URL, an @handle or any video from the channel.

- The channel is checked every 15 minutes to 12 hours (default 30 minutes), and new videos join the queue
- Options: skip members-only videos, skip Shorts, include live replays (TACO waits until the replay can be downloaded)
- Only new videos are analyzed at first; you can also choose to start with the latest N
- TACO checks only while it is running. Anything missed is picked up at the next start, from the 15 newest items in the feed

## Track podcasts

Paste an **Apple Podcasts** or **Spotify** show link, or the show's RSS URL. YouTube channels and podcasts share one page.

- Spotify shows are matched to their public RSS feed through Apple's directory. **Spotify exclusives** have no public feed and can't be tracked
- New episodes are downloaded and transcribed; frame analysis is skipped
- Short episodes can be skipped, and local audio files such as mp3 and m4a work too

**Faster checks at set times**: for a show that is published at a regular time, check as often as every 5 minutes in that window (for example weekdays 08:30–10:30). Normal checking resumes once the day's episode is found.

## Categories and reports

- Group channels and podcasts into categories. Each category can produce a **daily report** at a set time (default 22:00), once that day's items are analyzed
- "That day" means the publish date, not the analysis date
- A report has an overview, topics compared across channels with sources, agreement and disagreement, key figures and events, what to watch next and a one-sentence conclusion
- If TACO wasn't running at report time, the previous day's report is made at the next start
- Creating a report again makes a new version. Old versions are kept, and the new one starts with what changed
- **Weekly report**: covers the 7 days up to a day you choose (default Sunday 22:00), built from daily reports or item summaries
- **Automatic rewrite**: when new items for a day are finished after its report, the daily report is rewritten. You can turn this off per category

## Ask

Ask questions about every analyzed video, podcast and report. Each point in an answer has a numbered source; click it to see the episode and play from that second.

- Narrow it down by category, channel, source and time, or ask about a single episode or report
- Follow-up questions work within a conversation
- Search combines keywords with a meaning-based index built locally with Ollama's bge-m3

## Push reports to Telegram

1. In Telegram, find @BotFather → `/newbot` → pick a name and copy the bot token
2. Open your bot and press Start
3. Settings → Report push: paste the token, fetch the chat ID, save, send a test message, then turn on the main switch
4. In each category's settings, choose whether to push daily and weekly reports and which sections

The token is stored in `push.json`. Don't share that file.

## Glossary

Speech recognition often mishears names. Under Settings → Glossary, list the **correct terms**, which are given to Whisper and the AI as hints, and **corrections** ("wrong → right"), which are applied to transcripts, notes and summaries. You can also apply them to everything already analyzed.

## Suggested local models (RTX 5080 16GB)

| Use | Model | Notes |
|---|---|---|
| Summaries / translation | `qwen3:14b` | Good Chinese, fast; turn on deep thinking for more detail |
| Frame analysis | `qwen2.5vl:7b` | `qwen3-vl:8b` is an alternative |
| Speech recognition | `turbo` | Fast and accurate on a GPU |

## Files

- `app.py` web server and tray, `tva_core.py` analysis, `static/index.html` interface, `tva_watch.py` tracking and categories, `tva_report.py` reports
- Command line: `.\tva.bat "URL or file" --backend claude --model sonnet`
- Results are saved in `output\<channel>\<video title>\`. Downloaded videos are deleted after analysis
- Log: `tva_app.log`

## Development and release

- Interface text is written in Chinese in the code, with English in `static/en.json`. `python tools/i18n_check.py` lists anything untranslated
- `python tools/make_images.py` redraws both intro pictures from demo data (needs Microsoft Edge)
- `python tools/release.py "what changed"` checks the code, translations, install list and personal data, redraws the pictures, then commits and pushes to GitHub. If any check fails, nothing is uploaded

## License

[MIT](LICENSE): free to use, change and share as long as the license notice is kept. Other packages and AI models used here have their own licenses.
