# AutoReel AI

Turn long videos into script-aware short clips, then publish to Instagram and track analytics.
Runs fully locally and free: Python, FFmpeg, faster-whisper and Ollama.
https://github.com/user-attachments/assets/62578654-5e7a-4b63-a7e0-2a7e84b77d3a
## Why I built it
Cutting one long video into a Reel series by hand took hours: find good cut points, add subtitles, write captions, make covers and post each part on time. Doing that for three channels in three languages (English, Telugu, Hindi) was not realistic. AutoReel AI does all of it: drop a video in a folder and the parts post themselves, each ending on a cliffhanger.

## Architecture
```mermaid
flowchart LR
  subgraph Frontend
    D[Streamlit dashboard]
    TG[Telegram bot]
  end
  subgraph Pipeline [AI and media pipeline]
    I[Video inbox<br/>3 language folders] --> W[Transcribe<br/>faster-whisper]
    W --> P[Plan cuts<br/>suspense score + DP]
    P --> C[Captions<br/>Ollama LLM, JSON]
    C --> R[Render<br/>FFmpeg + Pillow covers]
  end
  subgraph Backend
    A[Autopilot service<br/>threads, locks]
    DB[(SQLite<br/>SQLAlchemy)]
  end
  R --> A
  D <--> DB
  TG <--> A
  A <--> DB
  A --> IG[Instagram Graph API<br/>3 accounts]
  A --> CR[Cloud relay<br/>Linux, SSH, systemd] --> IG
  IG --> AN[Analytics<br/>pandas] -.feedback.-> C
```

| Layer | What I used |
|---|---|
| Frontend | Streamlit dashboard (laptop or phone over Wi-Fi), Telegram bot (/status, /postnow, /pause) |
| Backend | Python CLI + Autopilot service (threads, PID locks, idempotent claims), SQLite + SQLAlchemy, pydantic-settings, Windows Task Scheduler |
| AI and media | faster-whisper (speech to text), suspense scoring + dynamic programming (cut planning), Ollama local LLM with JSON schema (captions in 3 languages), FFmpeg + ASS subtitles, Pillow covers |
| Integrations | Instagram Graph API (Reels, Stories, comments, insights), Cloudflare tunnel, Telegram Bot API |
| Cloud | Stdlib-only relay server on Linux (SSH/SCP, systemd) so posting continues while the laptop sleeps |
| Quality | pytest test suite, ruff, Git |

**Skills:** Python, system design, AI integration (speech to text, LLM prompting with JSON), algorithms (dynamic programming), video processing, REST APIs and OAuth tokens, concurrency and locking, SQL databases, testing, Linux/SSH/systemd, debugging, multilingual text (Telugu, Hindi).

## Status
- [x] Phase 1: project setup, config, database, logging, environment check
- [x] Phase 2: video ingest, FFprobe validation, audio extraction
- [x] Phase 3: transcription (faster-whisper) with resume, cache, SRT/VTT/TXT/JSON
- [x] Phase 4: script-aware clip planning (3 modes, explainable scores, local LLM titles)
- [x] Phase 5: rendering (9:16 blur/crop/fit, word-highlight subtitles, hook overlay, loudness, quality checks)
- [x] Phase 6: Streamlit dashboard (add videos, background tasks, review/edit/approve clips, preview renders)
- [x] Phase 7: grounded Instagram captions, hashtag filtering, review flags, editable post text
- [x] Phase 8: scheduled Instagram publishing (queue, worker, retries, duplicate protection, temporary public link)
- [x] Phase 9: Instagram insights collection, analytics dashboard, evidence-based suggestions
- [x] Several Instagram accounts (English, Telugu, Hindi): own language, times and limits (docs/ACCOUNTS.md)
- [x] Cloud server: posts while the laptop sleeps or is off (docs/CLOUD_SETUP.md)
- [x] YouTube channels (English, Telugu, Hindi): 18-22 minute parts in the original shape, own folders, times and limits, posted from the laptop or the cloud server (docs/YOUTUBE.md)
- [x] Telegram /delete + /confirm: take a Reel off Instagram, keep it as a draft, /postdraft to repost
- [x] Telegram /postnow: post the next part right away (others keep their times)
- [x] Interrupted videos continue automatically after a restart; one job per video
- [x] Own-subtitle detection (no OCR): videos that already have subtitles don't get a second set
- [x] Learns from analytics: best captions become examples, measured lessons guide new captions
- [x] Delete videos (files only or everything), full video auto-deleted 3 days after its last part
- [x] Series: 'Sand Falling • Part N' on covers/captions, #SeriesHashtag, series take turns (2 posts/day each), strict part order, 'Part N is out' comments, render-just-in-time, delete posted clips after 3 days
- [x] Suspense splitting: story parts of 1.5-3 min that end on cliffhangers (explainable suspense score)
- [x] Stories: every Reel is also posted as a Story (clips over 59 s get a trimmed Story copy)
- [x] Covers: auto-generated Reel cover images (real frame + big title + part badge)
- [x] Autopilot: starts with Windows, inbox folder automation, Telegram control, weekly reports
- [x] Send videos to the Telegram bot (up to 2 GB): pick the channel and series with buttons, it lands in the right inbox (docs/TELEGRAM_UPLOAD.md)
- [x] A story in several videos: the same series name goes on numbering (Part 13 after Part 12) and keeps the order
- [x] Late-post alerts on Telegram (with the reason), channel name on every waiting post, one automatic retry when Instagram can't process a video
- [x] `account-swap` for two channels saved the wrong way round, `redo-video` for a video heard in the wrong language

## Setup (Windows PowerShell)
```powershell
cd E:\Projects\autoreel-ai
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python -m autoreel.doctor
pytest
```

## Autopilot (hands-free)
See docs/AUTOPILOT.md: drop videos into `data\inbox`, control everything from Telegram.

## Dashboard
```powershell
python -m streamlit run autoreel/dashboard/app.py
```
Opens in your browser at http://localhost:8501.

## Command line
```powershell
python -m autoreel.cli probe "E:\Videos\talk.mp4"           # check a video
python -m autoreel.cli ingest "E:\Videos\talk.mp4" --mode hybrid
python -m autoreel.cli list                                  # see videos and jobs
python -m autoreel.cli extract-audio <video_id>              # 16 kHz mono WAV
python -m autoreel.cli transcribe <video_id>                 # speech to text
python -m autoreel.cli transcript <video_id>                 # show sentences
python -m autoreel.cli plan <video_id> --mode hybrid         # plan clips
python -m autoreel.cli clips <video_id> --details            # review the plan
python -m autoreel.cli clip-status <clip_id> approved        # approve / reject
python -m autoreel.cli render <video_id>                     # render approved clips
python -m autoreel.cli render <video_id> --all --theme boxed # render every clip
python -m autoreel.cli process <video_id>                    # transcribe + plan
python -m autoreel.cli captions <video_id>                   # Instagram captions
python -m autoreel.cli post-text <clip_id>                   # final caption text
python -m autoreel.cli ig-connect                            # connect Instagram (see docs/INSTAGRAM_SETUP.md)
python -m autoreel.cli schedule <video_id>                   # queue ready clips
python -m autoreel.cli queue                                 # see the queue
python -m autoreel.cli worker                                # post on schedule + collect stats
python -m autoreel.cli analytics-collect                     # fetch Reel numbers now
python -m autoreel.cli analytics                             # performance + suggestions
python -m autoreel.cli autopilot                             # everything, automatically
python -m autoreel.cli cover <clip_id>                       # remake a cover image
python -m autoreel.cli series <video_id> Sand Falling        # set the series name
python -m autoreel.cli render-upcoming                       # render parts due soon
python -m autoreel.cli cleanup                               # delete old posted clips
python -m autoreel.cli repost <post_id>                      # post again a deleted Reel
python -m autoreel.cli post-next [series word]               # post the next part soon
python -m autoreel.cli telegram-test                         # check Telegram
python -m autoreel.cli accounts                              # your Instagram accounts
python -m autoreel.cli account-add telugu --ig-id ID --language te
python -m autoreel.cli relay-setup / relay-sync / relay-status   # cloud server
python -m autoreel.cli delete-video <video_id>               # free space (stats kept)
python -m autoreel.cli telegram-setup                        # connect your Telegram bot
python -m autoreel.cli weekly-report                         # weekly summary now
```
Modes: `sequential` (story parts), `highlights` (best moments), `hybrid` (both).

## Project structure
```
autoreel/
  config.py         settings from .env
  database.py       SQLite engine and sessions
  models.py         Video and Job tables
  logging_setup.py  console + file logging
  doctor.py         environment check
  cli.py            command line interface
  ingest.py         validate, copy and register videos
  media/            FFprobe metadata and audio extraction
  transcription/    faster-whisper engine, sentences, exports
  jobs.py           job status updates
  planning/         topic boundaries, Mode A/B/C clip selection, scoring
  llm/              local Ollama client (titles, embeddings)
  render/           FFmpeg vertical rendering, ASS subtitles, output checks
  dashboard/        Streamlit app and background task runner
  captions/         grounded captions, hashtag checks, post text
  publish/          Instagram client, scheduler, worker, temporary public link
  analytics/        insights snapshots, report, recommendations
  automation/       autopilot loops, inbox pipeline, Telegram bot, weekly report
  series/           series names, hashtags, colors
scripts/            Windows auto-start install/uninstall
tests/              pytest tests
data/               videos, database, logs (not committed)
```
