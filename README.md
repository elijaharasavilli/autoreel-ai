# AutoReel AI

[![CI](https://github.com/elijaharasavilli/autoreel-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/elijaharasavilli/autoreel-ai/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**One long video in, a whole Instagram Reel series out.** AutoReel AI listens to a long video,
cuts it into parts that each end on a cliffhanger, writes the captions, renders vertical Reels
with subtitles and covers, and posts them on time by itself. It runs on a normal laptop, with
local AI, for free.

**[See how it cuts](https://elijaharasavilli.github.io/autoreel-ai/)**: a story, its suspense line and every cut. Then paste your own text
and see where it would stop. It runs in the browser, nothing to install.

## Demo video

https://github.com/user-attachments/assets/1e7ddcbe-2a62-4688-a422-a4d5926e9bb6

## Results

| | |
|---|---|
| Channels | 3 Instagram channels in 3 languages (English, Telugu, Hindi), each with its own posting times |
| Hands on work per video | Send the file to the Telegram bot (or drop it in a folder) and approve the parts. In full mode, not even that |
| Running cost | ₹0: local models (faster-whisper, Ollama) and a free cloud server |
| Code | About 14,000 lines of Python, 298 automated tests, CI on Python 3.11 to 3.13 |
| Always posting | A small cloud server takes over while the laptop sleeps |

## Features

- **Story parts that end on a cliffhanger.** It finds the best place to stop each part, so people want the next one.
- **Highlights mode.** Or it picks only the best stand alone moments.
- **Subtitles, covers and captions.** Vertical Reels with burned in subtitles, a cover with the series name, and an Instagram caption with hashtags.
- **English, Telugu and Hindi.** Each channel has its own language and its own posting times.
- **Posts by itself, in order.** Part 5 waits until Part 4 is live, and Part 4 gets a "Part 5 is out now" comment.
- **Telegram bot.** `/menu` has buttons for everything: watch and approve parts, posting times, videos a day, pause one channel, story parts or best clips.
- **Daily limit.** At most 4 Reels a day on a channel, checked again before every post, on the laptop and on the cloud server.
- **Cloud server.** A small free server keeps posting while the laptop sleeps.
- **YouTube too.** Long parts can go to a YouTube channel with their own title and thumbnail.
- **Analytics and a weekly report.** Views, saves and simple tips on what works.
- **Dashboard.** A local web page to add videos, edit clips and watch the queue.

## How it works

```mermaid
flowchart LR
  subgraph In [Video in]
    TG[Telegram bot<br/>up to 2 GB] --> I[Channel inbox]
    F[Folder drop] --> I
  end
  subgraph Pipeline [AI and media pipeline, on the laptop]
    I --> W[Speech to text<br/>faster-whisper]
    W --> P[Plan the parts<br/>suspense score + DP]
    P --> C[Captions<br/>Ollama, JSON schema]
    C --> R[Render<br/>FFmpeg + Pillow covers]
  end
  subgraph Out [Posting]
    R --> S[Scheduler<br/>per channel times]
    S --> IG[Instagram Graph API<br/>Reel, Story, comment]
    S --> CR[Cloud relay<br/>Oracle, SSH, systemd] --> IG
  end
  IG --> AN[Analytics] -.best captions teach new ones.-> C
  D[Streamlit dashboard] <--> DB[(SQLite)]
  S <--> DB
```

1. **A video comes in.** Drop it in a channel's inbox folder, or send it from your phone to the
   Telegram bot. The bot asks for the channel and the series name with buttons. Videos over
   20 MB come over Telegram's full connection (MTProto), up to 2 GB.
2. **It becomes a job.** Once the file stops changing it is checked with FFprobe and saved in the
   database with its channel, language and series.
3. **Speech to text.** faster-whisper writes every word with its time, on the CPU. The channel
   sets the language, so a Hindi channel is always heard as Hindi.
4. **Planning the parts.** Every sentence gets a suspense score (questions, twists, unfinished
   moments). Dynamic programming picks the cut points so each part is 1.5 to 3 minutes long and
   ends on the strongest cliffhanger it can. A long story that arrives as several files keeps
   one numbering: Part 13 follows Part 12.
5. **Captions.** A local model on Ollama writes the title, caption and hashtags in the channel's
   language. Its answer must match a JSON schema, so the code can trust every field. Captions
   that did well before are used as examples.
6. **Rendering.** FFmpeg makes a 9:16 video with burned in word by word subtitles and even
   loudness. Pillow draws a cover from a real frame with the part number.
7. **Scheduling.** Each channel has its own times. A later part never goes before an earlier one,
   and every post is claimed in the database before it is sent, so nothing posts twice.
8. **Posting.** A Cloudflare tunnel opens a public link for a moment, and the Instagram Graph API
   fetches the video and publishes it, with a Story and a "Part N is out" comment on the previous
   part. If Instagram can't process it, AutoReel makes the video again and retries once.

While the laptop sleeps, a free Oracle Cloud server posts the next few days of parts. The
Telegram bot reports every post, warns when one is late and says why, and clean up runs by
itself after 3 days.

## Tech stack

| Layer | What I used |
|---|---|
| Frontend | Streamlit dashboard (laptop or phone over Wi-Fi), Telegram bot with buttons |
| Backend | Python, SQLite + SQLAlchemy, pydantic-settings, a background Autopilot service with threads and locks, Windows Task Scheduler |
| AI and media | faster-whisper, suspense scoring + dynamic programming, Ollama local LLM with JSON schema output, FFmpeg + ASS subtitles, Pillow |
| Integrations | Instagram Graph API (Reels, Stories, comments, insights), YouTube Data API, Telegram Bot API + MTProto (Telethon), Cloudflare tunnel |
| Cloud | A relay server with only the standard library, on Linux (SSH, systemd) |
| Quality | pytest (298 tests), ruff, GitHub Actions on Python 3.11, 3.12 and 3.13 |

## Quick start (Windows)

You need [Python 3.11 to 3.13](https://www.python.org/downloads/), [FFmpeg](https://ffmpeg.org/download.html)
and [Ollama](https://ollama.com) on the PATH.

```powershell
# 1. Get the code
git clone https://github.com/elijaharasavilli/autoreel-ai.git
cd autoreel-ai

# 2. Install
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
ollama pull qwen3.5:2b

# 3. Settings: open .env and fill in what you use (every setting is explained inside)
Copy-Item .env.example .env

# 4. Check everything is ready, then run the tests
python -m autoreel.doctor
python -m pytest -q

# 5. Open the dashboard, or let Autopilot run everything
python -m streamlit run autoreel/dashboard/app.py
python -m autoreel.cli autopilot
```

Then connect your accounts: [Instagram](docs/INSTAGRAM_SETUP.md),
[several channels](docs/ACCOUNTS.md), [Telegram bot](docs/AUTOPILOT.md),
[videos from Telegram](docs/TELEGRAM_UPLOAD.md), [cloud server](docs/CLOUD_SETUP.md) and
[YouTube](docs/YOUTUBE.md). To start Autopilot with Windows:
`powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1`

## What I learned

- **Where you cut matters more than the editing.** The first planner cut at calm topic changes,
  so parts ended flat. Scoring every sentence for suspense and letting dynamic programming end
  each part on the strongest cliffhanger gives people a reason to open the next part.
- **Local AI needs guard rails.** A small model on a laptop writes good captions, but it can
  drift from the format. Asking for a JSON schema and checking every field made it reliable.
- **Posting is a distributed system.** A laptop, a cloud server, a dashboard and a background
  worker can all touch the same post. Claiming a post in the database before posting, and
  telling a busy post from a stuck one, is what stopped double posts.
- **One wrong setting spreads.** Two channels saved the wrong way round meant a Hindi video was
  transcribed as Telugu and posted on the wrong channel. Now the language comes from the channel,
  `account-swap` fixes a mix up without losing any post, and `redo-video` remakes the parts.
- **Things fail when nobody is watching.** Instagram sometimes can't process a video, the
  internet drops, the laptop sleeps. Retries, late alerts with the reason, and a server that
  takes over made it something I can leave running.

## Command line

Everything the dashboard does also works from the terminal:
`python -m autoreel.cli <command>`. The main ones:

| Command | What it does |
|---|---|
| `autopilot` | Run everything: inbox, posting, Telegram, reports |
| `ingest <file>` / `process <video_id>` | Add a video, then transcribe and plan it |
| `clips <video_id> --details` | Review the planned parts and their scores |
| `render <video_id>` / `captions <video_id>` | Make the Reels and their captions |
| `schedule <video_id>` / `queue` | Put parts in the queue and see it |
| `series <video_id> <name>` | Set the series name |
| `accounts` / `account-add` / `account-swap` | Manage channels |
| `redo-video <video_id or series word>` | Make a video's parts again (e.g. heard in the wrong language) |
| `relay-setup` / `relay-status` | Connect and check the cloud server |
| `analytics` | Performance and suggestions |
| `cleanup` / `delete-video <video_id>` | Free disk space (stats are kept) |

`python -m autoreel.cli --help` lists all of them.

## Project structure

```
autoreel/
  cli.py, config.py, database.py, models.py, doctor.py
  automation/     Autopilot loops, inbox pipeline, Telegram bot and video drop, weekly report
  transcription/  faster-whisper engine, sentences, SRT/VTT/JSON export
  planning/       suspense scoring, topic boundaries, dynamic programming cut planner
  llm/            Ollama client (captions, embeddings)
  captions/       grounded captions, hashtags, language rules
  render/         FFmpeg vertical render, ASS subtitles, covers
  publish/        Instagram and YouTube clients, scheduler, publisher, tunnel, accounts
  relay/          cloud server, handover over SSH
  series/         series names, numbering across files
  analytics/      insights, reports, learning from the best posts
  dashboard/      Streamlit app
  media/          FFprobe, audio, locks, clean up
docs/             setup guides
scripts/          Windows auto start, cloud server install, data of the web page
docs/index.html   The web page that shows the cuts (docs/page: data, planner, drawings)
tests/            329 pytest tests
```

## License

[MIT](LICENSE). Made by Elijah Arasavilli.
